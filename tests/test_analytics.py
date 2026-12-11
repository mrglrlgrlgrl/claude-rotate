"""Offline tests for claude-rotate analytics: SSE usage capture, pricing,
cost math, and aggregate_audit rollups/alerts/roster."""
import asyncio
import contextlib
import io
import json
import sys
import tempfile
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rotator as R

PASS = 0


def check(name, cond):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        sys.exit(1)
    PASS += 1


# --- usage_from_sse: max-accumulate across events, ignore junk ---
sink = {}
sse = (
    'event: message_start\n'
    'data: {"message": {"usage": {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 200}}}\n\n'
    'event: message_delta\n'
    'data: {"usage": {"output_tokens": 42}}\n\n'
    'data: {broken json with "usage" inside}\n'
    'data: [DONE]\n'
)
R.usage_from_sse(sse, sink)
check("sse captures input_tokens", sink.get("input_tokens") == 10)
check("sse max-accumulates output_tokens", sink.get("output_tokens") == 42)
check("sse captures cache reads", sink.get("cache_read_input_tokens") == 200)

# --- summarize_usage ---
check("summarize None → None", R.summarize_usage(None) is None)
check("summarize fills zeros", R.summarize_usage({"input_tokens": 5}) == {
    "input_tokens": 5, "output_tokens": 0,
    "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})

# --- price_for: substring match + default ---
check("opus priced", R.price_for("claude-opus-5") == [5.0, 25.0])
check("fable priced", R.price_for("claude-fable-5") == [10.0, 50.0])
check("unknown model → default", R.price_for("weird-model-9") == R.DEFAULT_PRICE)
check("None model → default", R.price_for(None) == R.DEFAULT_PRICE)

# --- api_cost: in + out + cache read 0.1x + cache write 1.25x ---
u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
     "cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000}
# opus: 5 + 25 + 0.5 + 6.25
check("api_cost math (opus)", abs(R.api_cost("claude-opus-5", u) - 36.75) < 1e-9)
check("api_cost empty usage is 0", R.api_cost("claude-opus-5", {}) == 0.0)

# --- aggregate_audit: rollups, window cut-off, alerts, roster ---
tmp = Path(tempfile.mkdtemp())
R.AUDIT_PATH = tmp / "audit.jsonl"
R.CFG["devices"] = {"laptop": "key-laptop-abcd", "ci-box": "key-ci-efgh", "idle-dev": "key-idle-ijkl"}
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
R.STATE = {"active_account": "a", "events": [],
           "accounts": {"a": {"util_5h": 0.85, "reset_5h": time.time() + 3600}, "b": {}}}

FMT = "%Y-%m-%dT%H:%M:%S%z"
now = time.time()


def rec(ts, device, model, account, inp=0, out=0, cr=0, cw=0):
    return {"ts": time.strftime(FMT, time.localtime(ts)), "device": device,
            "model": model, "account": account, "status": 200,
            "usage": {"input_tokens": inp, "output_tokens": out,
                      "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}}


records = [
    rec(now - 60, "laptop", "claude-opus-5", "a", inp=1000, out=500),        # last hour, expensive
    rec(now - 7200, "laptop", "claude-haiku-4-5", "a", inp=2000, out=100),   # today, outside hour
    rec(now - 90000, "laptop", "claude-opus-5", "a", inp=9999, out=9999),    # >24h → excluded
    rec(now - 120, "ci-box", "claude-sonnet-5", "b", inp=6_000_000, out=10), # token/hour alert
]
with R.AUDIT_PATH.open("w") as f:
    for r in records:
        f.write(json.dumps(r) + "\n")
    f.write("not json\n")  # must be skipped, not crash

agg = R.aggregate_audit()

check("old record excluded from device rollup",
      agg["by_device"]["laptop"]["requests"] == 2)
check("device rollup sums tokens",
      agg["by_device"]["laptop"]["input_tokens"] == 3000)
check("model rollup present", agg["by_model"]["claude-opus-5"]["requests"] == 1)
check("account rollup present", agg["by_account"]["b"]["requests"] == 1)
check("cost accumulated", agg["by_device"]["laptop"]["cost_usd"] > 0)

alert_texts = " | ".join(a["text"] for a in agg["alerts"])
check("token/hour alert fires", "ci-box" in alert_texts and "6,000,010" in alert_texts)
check("expensive-model alert fires", "laptop / claude-opus-5" in alert_texts)
check("util warn alert fires", "a 5h window at 85%" in alert_texts)

check("no token alert without a 401", "refused its token" not in alert_texts)


def with_status(ts, account, status):
    r = rec(ts, "laptop", "claude-haiku-4-5", account)
    r["status"] = status
    return r


with R.AUDIT_PATH.open("a") as f:
    for r in (with_status(now - 30, "a", 401), with_status(now - 20, "a", 401),
              with_status(now - 7200, "b", 401), with_status(now - 10, "b", 403)):
        f.write(json.dumps(r) + "\n")
token_alerts = [x["text"] for x in R.aggregate_audit()["alerts"]
                if "refused its token" in x["text"]]
check("recent 401s give one warn alert naming the account, with the count",
      token_alerts == ["a: upstream refused its token (401) 2 times in the last "
                       "hour; renew it with add-account/add-token"])
check("a 401 older than an hour and a 403 give none",
      not any(t.startswith("b:") for t in token_alerts))

# --- alerts.webhook_url: partial alerts object, one POST per alert per hour ---
HOOK = "http://hooks.test/secret-path"
R.ALERT_CFG = R.settings({"devices": {}, "accounts": [], "alerts": {"webhook_url": HOOK}})["ALERT_CFG"]
check("an alerts object holding only webhook_url keeps the default rules",
      R.ALERT_CFG == {**R.DEFAULT_ALERTS, "webhook_url": HOOK})
check("...and the default rules still alert (no KeyError)",
      any("ci-box consumed 6,000,010 tokens" in x["text"] for x in R.aggregate_audit()["alerts"]))
full = {"device_tokens_per_hour": 1, "expensive_model_patterns": ["x"], "util_warn": 0.5}
check("a full alerts object behaves as before",
      R.settings({"devices": {}, "accounts": [], "alerts": full})["ALERT_CFG"] == full)

posted = []


def receiver(request):
    posted.append(json.loads(request.content))
    return httpx.Response(200)


def send(handler):
    R.webhook_client = httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                         timeout=httpx.Timeout(5.0))
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        asyncio.run(R.send_alert_webhook())
    return err.getvalue()


R.ALERT_SENT.clear()
now_alerts = [x["text"] for x in R.aggregate_audit()["alerts"]]
send(receiver)
check("each active alert is posted once, with text, level and ts",
      sorted(p["text"] for p in posted) == sorted(now_alerts) and len(posted) >= 2
      and all(set(p) == {"text", "level", "ts"} for p in posted)
      and {p["level"] for p in posted} == {"warn", "info"})
n = len(posted)
send(receiver)
check("a second evaluation within the hour sends nothing", len(posted) == n)
for t in R.ALERT_SENT:
    R.ALERT_SENT[t] -= 3601
send(receiver)
check("an alert is sent again after an hour", len(posted) == 2 * n)

# Alerts are deduped by a stable key per rule and subject, not by their text,
# which embeds counts that move.
keys = [x["key"] for x in R.aggregate_audit()["alerts"]]
check("every alert has a key, and the keys are unique within one evaluation",
      len(keys) >= 4 and len(set(keys)) == len(keys)
      and {"partial", "device_tokens:ci-box", "expensive_model:laptop / claude-opus-5",
           "token_refused:a", "util_5h:a"} <= set(keys))
with R.AUDIT_PATH.open("a") as f:
    f.write(json.dumps(with_status(now - 5, "a", 401)) + "\n")
    f.write(json.dumps(rec(now - 4, "ci-box", "claude-sonnet-5", "b", inp=1000)) + "\n")
changed = [x["text"] for x in R.aggregate_audit()["alerts"]]
check("the 401 count and the token total changed in the alert texts",
      any("(401) 3 times" in t for t in changed) and any("6,001,010" in t for t in changed))
m = len(posted)
send(receiver)
check("a changed count inside the hour posts nothing", len(posted) == m)
with R.AUDIT_PATH.open("a") as f:
    f.write(json.dumps(with_status(now - 3, "b", 401)) + "\n")
send(receiver)
check("a 401 for a second account posts exactly one new alert, for that account",
      len(posted) == m + 1 and posted[-1]["text"].startswith("b: upstream refused its token"))
m = len(posted)
for k in R.ALERT_SENT:
    R.ALERT_SENT[k] -= 3601
send(receiver)
check("after an hour the alerts post again, with the current count in the text",
      len(posted) == m + len(keys) + 1
      and any(p["text"].startswith("a: upstream refused its token (401) 3 times")
              for p in posted[m:]))
n = len(posted)  # the checks below count from here
R.ALERT_CFG ={k: v for k, v in R.ALERT_CFG.items() if k != "webhook_url"}
R.ALERT_SENT.clear()
send(receiver)
check("with no webhook_url nothing is sent", len(posted) == n)

# Only the 401 alerts (one per refused account) are left active, so each failed
# POST prints one warning. The unparsable audit line above set the
# partial-history alert; clear it.
R._AUDIT_CACHE["limited_until"] = 0
R.ALERT_CFG = {"device_tokens_per_hour": 10**12, "expensive_model_patterns": [],
               "util_warn": 2.0, "webhook_url": HOOK}
N_ACTIVE = len(R.aggregate_audit()["alerts"])


def timing_out(request):
    raise httpx.ReadTimeout("slow", request=request)


for name, handler in (("a 500", lambda request: httpx.Response(500)), ("a timeout", timing_out)):
    R.ALERT_SENT.clear()
    err = send(handler)
    check(f"{name} prints one warning without the URL and does not raise",
          err.count("warning: alert webhook failed") == N_ACTIVE and "secret-path" not in err)
    check(f"{name} is not retried within the hour", send(handler) == "")

devs = agg["devices"]
check("roster covers idle device too", "idle-dev" in devs)
check("recent device online", devs["laptop"]["online"] is True)
check("idle device offline, never seen",
      devs["idle-dev"]["online"] is False and devs["idle-dev"]["last_seen_min"] is None)
check("roster last-hour counters", devs["ci-box"]["req_1h"] == 1
      and devs["ci-box"]["tokens_1h"] == 6_000_010)
check("roster shows key suffix", devs["laptop"]["key_suffix"] == "…abcd")
check("roster last model/account", devs["laptop"]["last_model"] == "claude-opus-5"
      and devs["laptop"]["last_account"] == "a")

# --- weekly chart: summed usage dropping at resets, weights, run-out projection ---
H = 3600
old_a, new_a, rb = now - 20 * H, now - 20 * H + 7 * 86400, now + 50 * H


def weekly_state(ua, ub):
    R.STATE = {"active_account": "a", "events": [], "accounts": {
        "a": {"util_7d": ua, "reset_7d": new_a}, "b": {"util_7d": ub, "reset_7d": rb}}}


R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
R.HISTORY = [{"ts": now - 30 * H, "accounts": {"a": [0.90, old_a], "b": [0.20, rb]}},
             {"ts": now - 20 * H, "accounts": {"a": [0.00, old_a], "b": [0.20, rb]}},  # a's week reset
             {"ts": now - 10 * H, "accounts": {"a": [0.10, new_a], "b": [0.30, rb]}}]
weekly_state(0.30, 0.30)
s = R.weekly_series(now)
check("chart sums each account's current weekly usage, dropping at a reset",
      [p[1] for p in s] == [110, 20, 40, 60])
check("capacity sums the weights", [p[2] for p in s] == [200, 200, 200, 200])
check("spent counts rises after the first sample, a new window in full",
      [p[3] for p in s] == [0, 0, 20, 40])

out = R.weekly_outlook(now)
# All three stretches (10 h each) start inside the last 7 days, so each weighs 1 and
# every one is available (b is under its allowance): rate = (0 + 20 + 20) / 30 h
# = 4/3 points/h = 32.0/day.
check("rate weighted over all history; the series goes out without spent",
      out["rate_per_day"] == 32.0 and out["capacity"] == 200
      and [len(p) for p in out["series"]] == [3, 3, 3, 3])
proj = out["projection"]
# Spend 4/3 points/h consume-first (b resets first). b resets at +50 h: 66.7 spent into
# b (30 -> 96.7), total 126.7, then b drops to 0 (total 30). a resets at +148 h: 98 h x
# 4/3 = 130.7 spent, a fills to 100 (70) and b takes 60.7, total 160.7, then a drops to
# 0 (60.7). The 7.5-day horizon (+180 h) adds 32 h x 4/3 = 42.7: b fills (39.3) and a
# takes 3.3, total 103.3. Nothing runs out first, so there is no ETA.
def proj_at(points, t):
    """The projected usage at instant t: the points there, in order (before, after a reset)."""
    return [p[1] for p in points if p[0] == round(t)]


check("7.5-day projection drops usage at each reset",
      proj_at(proj, now + 50 * H) == [126.7, 30] and proj_at(proj, new_a) == [160.7, 60.7]
      and proj_at(proj, now + 7.5 * 86400) == [103.3] and proj[0][1] == 60)
check("projected capacity stays flat", all(p[2] == 200 for p in proj))
check("no shortfall inside the horizon: no ETA, projection ends at 7.5 days",
      out["eta"] is None and out["back"] is None and out["back_account"] is None
      and proj[-1][0] == round(now + 7.5 * 86400))

weekly_state(0.95, 0.95)
out = R.weekly_outlook(now)
# Stretch rises 0, 20 and 150 (a 0.10 -> 0.95 plus b 0.30 -> 0.95) over 30 h: rate =
# 170 / 30 h = 17/3 points/h. 10 points are left, so everything runs out 30/17 h on.
check("run-out ETA when the remaining 10 points go at 17/3 points/h",
      abs(out["eta"] - (now + 30 / 17 * H)) <= 1 and out["back"] == round(rb)
      and out["back_account"] == "b")

R.ACCOUNTS["b"]["weight"] = 0.25  # b becomes a quarter-size plan
weekly_state(0.30, 0.30)
check("weights scale an account's share", R.weekly_series(now)[-1][1:3] == [37.5, 125])
R.ACCOUNTS["b"] = {"name": "b", "disabled": True}
check("disabled accounts leave the chart", R.weekly_series(now)[-1][1:3] == [30, 100])
R.ACCOUNTS["b"] = {"name": "b"}

R.HISTORY = [{"ts": now - 20 * H, "accounts": {"a": [0.50, now + 5 * H], "b": [0.50, rb]}},
             {"ts": now - 10 * H, "accounts": {"a": [1.00, now + 5 * H], "b": [1.00, rb]}}]
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 1.0, "reset_7d": now + 5 * H}, "b": {"util_7d": 1.0, "reset_7d": rb}}}
out = R.weekly_outlook(now)
check("rate ignores time at the limit: 100 points in the 10 h with quota left",
      out["rate_per_day"] == 240.0 and abs(out["eta"] - now) <= 1 and out["back_account"] == "a")

# flat usage over all history: no rate, so a note and no projection
R.HISTORY = [{"ts": now - 20 * H, "accounts": {"a": [0.40, now + 5 * H], "b": [0.40, rb]}},
             {"ts": now - 10 * H, "accounts": {"a": [0.40, now + 5 * H], "b": [0.40, rb]}}]
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 0.4, "reset_7d": now + 5 * H}, "b": {"util_7d": 0.4, "reset_7d": rb}}}
out = R.weekly_outlook(now)
check("flat weekly usage: the note says it did not rise, with no projection or ETA",
      out["note"] == "weekly usage did not rise in the usage history"
      and out["rate_per_day"] == 0.0 and out["projection"] == [] and out["eta"] is None)

# a weekly reset already past is rolled forward by 7 days before the forecast
past = now - 5 * H
R.HISTORY = [{"ts": now - 20 * H, "accounts": {"a": [0.50, past], "b": [0.50, rb]}},
             {"ts": now - 10 * H, "accounts": {"a": [1.00, past], "b": [1.00, rb]}}]
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 1.0, "reset_7d": past}, "b": {"util_7d": 1.0, "reset_7d": rb}}}
out = R.weekly_outlook(now)
check("a past weekly reset is rolled forward 7 days: it is the one used as the quota return",
      out["back_account"] == "b" and abs(out["back"] - rb) <= 1)
R.STATE["accounts"]["b"]["reset_7d"] = now + 9 * 86400
R.HISTORY[0]["accounts"]["b"][1] = R.HISTORY[1]["accounts"]["b"][1] = now + 9 * 86400
out = R.weekly_outlook(now)
check("the rolled reset (past + 7 days) is the soonest return, within 1 s",
      out["back_account"] == "a" and abs(out["back"] - (past + 7 * 86400)) <= 1)

# A rate high enough to spend all capacity inside the horizon. b starts at 0.0, so each
# 10 h stretch rises 20 points (b +20; a +10, b +10; a +20), all weight 1 and all
# available (under the 1.0 allowance):
# rate = 60 / 30 h = 2 points/h = 48.0/day. Now both accounts are at 30 (60 of 200).
# b resets at +50 h with its week fully used (-100): at 2 points/h usage reaches 60 + 100 =
# 160 just before, drops to 60. Consume-first, 60 more points are spent at 2/h by +120 h:
# usage 200 = capacity, so everything is spent (the ETA). Usage then pauses flat at 200
# until a resets at +148 h (-100, to 100), and spends 32 h x 2 = 64 more by the 7.5-day
# horizon (+180 h): 164.
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
R.HISTORY = [{"ts": now - 30 * H, "accounts": {"a": [0.90, old_a], "b": [0.00, rb]}},
             {"ts": now - 20 * H, "accounts": {"a": [0.00, old_a], "b": [0.20, rb]}},
             {"ts": now - 10 * H, "accounts": {"a": [0.10, new_a], "b": [0.30, rb]}}]
weekly_state(0.30, 0.30)
out = R.weekly_outlook(now)
check("a high weighted rate: the projection pauses flat at capacity and resumes at a's reset",
      out["rate_per_day"] == 48.0
      and proj_at(out["projection"], now + 50 * H) == [160, 60]
      and proj_at(out["projection"], now + 120 * H) == [200]
      and proj_at(out["projection"], new_a - 1800) == [200]
      and proj_at(out["projection"], new_a) == [200, 100]
      and proj_at(out["projection"], now + 7.5 * 86400) == [164]
      and all(p[2] == 200 for p in out["projection"]))
check("high rate: ETA is the first shortfall at +120 h; quota returns at a's reset",
      abs(out["eta"] - (now + 120 * H)) <= 5 and out["back"] == round(new_a)
      and out["back_account"] == "a")

# A weekly cap holds an account's projected use. a (cap 0.3) resets first, at +30 h, b
# (uncapped) at +100 h. Each 10 h stretch rises 20 points, so the rate is 2 points/h;
# both start at 0.20. a takes 10 points up to its cap, b the other 50 by +30 h, so the
# total before a's reset is 40 + 60 = 100 and the drop is a's cap x weight, 30 (the old
# model filled a to 100 and dropped 80).
R.ACCOUNTS = {"a": {"name": "a", "weekly_cap": 0.3}, "b": {"name": "b"}}
ra, rb2 = now + 30 * H, now + 100 * H
R.HISTORY = [{"ts": now - 20 * H, "accounts": {"a": [0.00, ra], "b": [0.00, rb2]}},
             {"ts": now - 10 * H, "accounts": {"a": [0.10, ra], "b": [0.10, rb2]}}]
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 0.2, "reset_7d": ra}, "b": {"util_7d": 0.2, "reset_7d": rb2}}}
out = R.weekly_outlook(now)
check("a capped account's projected reset drop is its cap, the rest of the demand lands on b",
      out["rate_per_day"] == 48.0 and proj_at(out["projection"], ra) == [100, 70]
      and proj_at(out["projection"], ra - 1800) == [99])

# 5h limits hold an account's projected use. a has k = 5 (5h rises 5x its weekly rises),
# so one 5h window lets it use 20 points. It is 5h-limited until +2 h, then spends 20 in
# each window (+2 h to +7 h, +7 h to +12 h) and resets at +12 h; b resets at +100 h.
# Alone, a runs 20 -> 40 by +7 h and 60 just before its reset: the drop is 60, below 100.
# With b (rate 7.5 points/h, more than a's 4/h), b takes the excess: 30 + 7.5 x 12 = 120
# before a's reset, and 60 after (b's 10 + 50).
ra, rb2, r5 = now + 12 * H, now + 100 * H, now + 2 * H
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
R.HISTORY = [{"ts": now - 4 * H, "accounts": {"a": [0.00, ra, 0.0, r5], "b": [0.00, rb2]}},
             {"ts": now - 2 * H, "accounts": {"a": [0.10, ra, 0.5, r5], "b": [0.05, rb2]}}]
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 0.2, "util_5h": 1.0, "reset_7d": ra, "reset_5h": r5},
    "b": {"util_7d": 0.1, "reset_7d": rb2}}}
out = R.weekly_outlook(now)
check("5h limit: with b, the excess over a's 20 per window goes to b",
      out["rate_per_day"] == 180.0 and proj_at(out["projection"], ra) == [120, 60])
R.ACCOUNTS["b"]["disabled"] = True
out = R.weekly_outlook(now)
alone = out["projection"]
check("5h limit: a alone rises 0 while 5h-limited, then at most 20 per 5h window",
      proj_at(alone, now + 2 * H) == [20] and proj_at(alone, now + 7 * H) == [40]
      and proj_at(alone, ra) == [60, 0])
check("5h limit: the reset drop equals the projected use just before it, below 100",
      max(p[1] for p in alone if p[0] < round(ra)) == 60)
R.ACCOUNTS["b"] = {"name": "b"}

# Pacing holds an account's projected use under its rising allowance. a is paced with no
# cap and resets at +84 h (half way through its week); b is disabled. The rate is 10
# points/h, far above the allowance, so a sits at it as it rises.
R.ACCOUNTS = {"a": {"name": "a", "weekly_pacing": True}, "b": {"name": "b", "disabled": True}}
rp = now + 84 * H
R.HISTORY = [{"ts": now - 4 * H, "accounts": {"a": [0.00, rp]}},
             {"ts": now - 2 * H, "accounts": {"a": [0.20, rp]}}]
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 0.4, "reset_7d": rp}, "b": {"util_7d": 0.0, "reset_7d": rp}}}
out = R.weekly_outlook(now)
mid = proj_at(out["projection"], now + 24 * H)
allow = R.cap_allowance("a", rp, now + 24 * H) * 100
check("paced account: projected use at mid-week is at most the allowance then",
      len(mid) == 1 and mid[0] <= allow + 0.05 and abs(mid[0] - allow) <= 0.35 and allow > 50
      and all(p[1] <= R.cap_allowance("a", rp, p[0]) * 100 + 0.05
              for p in out["projection"] if p[0] < round(rp)))

R.HISTORY = []
check("no rate without an hour of history", R.weekly_outlook(now)["eta"] is None
      and "not enough history" in R.weekly_outlook(now)["note"])
check("no history: rate_calc is present with zero hours beside the note",
      R.weekly_outlook(now)["rate_calc"]["recent_h"] == 0.0 and R.weekly_outlook(now)["rate_calc"]["older_h"] == 0.0
      and R.weekly_outlook(now)["rate_calc"]["history_h"] == 0.0 and R.weekly_outlook(now)["rate_calc"]["min_h"] == 1.0
      and R.weekly_outlook(now)["rate_per_day"] is None)


# 14 days of hourly samples, one weight-1 account. Week 1 (hours 0-167) rises 0.25
# points/h (6/day); its reset lands at hour 168, where week 2 starts with that first
# hour's 0.25 counted in full, so the older week spends 42 points over 168 h. Week 2 is
# the last 7 days: `recent` points per hour until hour 312, then `last` points/h for the last day.
def burn_fixture(recent, last):
    def used(h):
        if h < 168:
            return 0.25 * h
        return 0.25 + recent * (min(h, 312) - 168) + (last * (h - 312) if h > 312 else 0)
    R.ACCOUNTS = {"a": {"name": "a"}}
    r1, r2 = now - 7 * 86400, now + 86400
    R.HISTORY = [{"ts": now - (336 - h) * H, "accounts": {"a": [used(h) / 100, r1 if h < 168 else r2]}}
                 for h in range(336)]
    R.STATE = {"active_account": "a", "events": [], "accounts": {
        "a": {"util_7d": used(336) / 100, "reset_7d": r2}}}
    return R.weekly_outlook(now)


# Last 7 days: 6/day for 6 days (36 points) and 24 on the last day = 60 points in 168 h at
# weight 1; the older week is 42 points in 168 h at weight 0.25. rate = (60 + 0.25 x 42)
# / (7 + 0.25 x 7 days) = 70.5 / 8.75 = 8.06 points/day. The old 24 h rate was 24.0.
out = burn_fixture(0.25, 1.0)
check("busy last day: the burn rate is weighted to 8.1/day, not the last day's 24.0",
      out["rate_per_day"] == 8.1)
# The working the panel shows: recent_h 168 (hours 168-335 and the last sample to now), 60
# points; older_h 168, 42 points. A stretch's start is the series point's ts, rounded to the
# second, so with now's fraction under .5 the hour-168 stretch starts a hair before `recent`
# and counts in the older tier: then 167 h / 59.75 points and 169 h / 42.25 points. Either
# way the tiers sum to 336 h and 102 points. rate_calc holds exactly the inputs of the rate.
rc = out["rate_calc"]
check("rate_calc on the burn fixture: hours, rises and weights of the two tiers",
      (rc["recent_h"], rc["older_h"], rc["recent_rise"], rc["older_rise"])
      in [(168.0, 168.0, 60.0, 42.0), (167.0, 169.0, 59.7, 42.2), (167.0, 169.0, 59.8, 42.2),
          (167.0, 169.0, 59.8, 42.3)]  # the .25 rises round either way
      and abs(rc["recent_rise"] + rc["older_rise"] - 102.0) <= 0.1
      and rc["recent_h"] + rc["older_h"] == 336.0 and rc["history_h"] == 336.0
      and rc["older_weight"] == 0.25 and rc["recent_days"] == 7 and rc["history_days"] == 14
      and rc["min_h"] == 1.0)
check("rate_calc recomputes to the reported rate: (60 + 0.25 x 42) / (168 + 0.25 x 168) x 24",
      round((rc["recent_rise"] + rc["older_weight"] * rc["older_rise"])
            / (rc["recent_h"] + rc["older_weight"] * rc["older_h"]) * 24, 1) == out["rate_per_day"])
# Last 7 days at 12/day = 84 points: (84 + 0.25 x 42) / 8.75 = 94.5 / 8.75 = 10.8/day.
out = burn_fixture(0.5, 0.5)
check("steady 12/day last week over 6/day before: weighted burn rate 10.8/day",
      out["rate_per_day"] == 10.8)

# paced out by weekly_pacing: the first 12 h run at 1 point/h at 0.60+ usage, above the
# allowance at the sample's time (pacing, 0m look-ahead), so they are left out; the last 12 h
# rise 0.2 points/h under it. rate = 12 x 0.2 / 12 h = 0.2 points/h = 4.8/day; counting the
# paced-out stretches too would give (11 + 2.4) / 24 h = 13.4/day.
R.ACCOUNTS = {"a": {"name": "a", "weekly_pacing": True, "pace_lookahead": "0m"}}
R.HISTORY = [{"ts": now - (24 - i) * H, "accounts": {"a": [0.60 + 0.01 * i, now + 3.5 * 86400]}}
             for i in range(12)] \
    + [{"ts": now - (12 - i) * H, "accounts": {"a": [0.002 * i, now + 6 * 86400]}}
       for i in range(12)]
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 0.024, "reset_7d": now + 6 * 86400}}}
check("a stretch when every account is at its paced allowance is left out of the burn rate",
      R.weekly_outlook(now)["rate_per_day"] == 4.8)

# --- weekly demand: 7 days of the burn rate against combined capacity ---
# The window, the minimum of counted hours and the pacing exclusion belong to the burn rate
# (weekly_outlook, tested above); weekly_demand takes that rate and has none of its own.
R.ACCOUNTS = {"a": {"name": "a", "weekly_cap": 0.3}, "b": {"name": "b", "weekly_cap": 0.3}}
R.STATE = {"active_account": "a", "events": [], "accounts": {
    n: {"util_7d": 0.24, "reset_7d": now + 20 * H} for n in "ab"}}
d = R.weekly_demand(96.0)
check("week_pct is 7 days of the rate; capacity sums weight x weekly_cap",
      d["week_pct"] == 672.0 and d["capacity_pct"] == 60.0 and d["accounts_needed"] == 7
      and d["shortfall_pct"] == 612.0 and d["note"] is None)
check("the demand carries no rate or counted hours of its own",
      set(d) == {"week_pct", "capacity_pct", "accounts_needed", "shortfall_pct", "note"})
R.ACCOUNTS = {n: {"name": n} for n in "ab"}
check("no weekly_cap means capacity 100% per account", R.weekly_demand(96.0)["capacity_pct"] == 200.0)
R.ACCOUNTS = {n: {"name": n, "weekly_cap": 0.5} for n in "ab"}
check("a 7-day cap of 0.5 halves capacity_pct", R.weekly_demand(96.0)["capacity_pct"] == 100.0)
R.ACCOUNTS = {n: {"name": n} for n in "ab"}
d = R.weekly_demand(None)
check("no rate gives the note and nulls",
      d["note"] == "not enough history with an account available yet"
      and all(d[k] is None for k in ("week_pct", "capacity_pct", "accounts_needed", "shortfall_pct")))
check("a zero rate needs no accounts", R.weekly_demand(0.0)["week_pct"] == 0.0
      and R.weekly_demand(0.0)["accounts_needed"] == 0 and R.weekly_demand(0.0)["shortfall_pct"] == 0.0)
d = R.weekly_demand(57.3)
check("accounts_needed rounds up: week_pct 401.1 gives 5", d["week_pct"] == 401.1
      and d["accounts_needed"] == 5)
d = R.weekly_demand(57.0)
check("week_pct just under 400 gives 4 accounts", d["week_pct"] == 399.0
      and d["accounts_needed"] == 4)

# /rotate/status builds the outlook once: demand.week_pct is 7 x weekly.rate_per_day
R.ACCOUNTS = {n: {"name": n, "weekly_cap": 0.3} for n in "ab"}
R.HISTORY = [{"ts": now - (24 - i) * H, "accounts": {n: [0.02 * i, now + 100 * H] for n in "ab"}}
             for i in range(24)]
R.STATE = {"active_account": "a", "events": [], "accounts": {
    n: {"util_7d": 0.48, "reset_7d": now + 100 * H} for n in "ab"}}
R.PANEL_TAILNET = True
status = asyncio.run(R.rotate_status(type("Req", (), {"headers": {"tailscale-user-login": "x"}})()))
wk = status["weekly"]
check("/rotate/status: weekly.demand.week_pct is 7 x weekly.rate_per_day",
      wk["rate_per_day"] is not None and wk["demand"]["week_pct"] == round(7 * wk["rate_per_day"], 1)
      and wk["demand"]["note"] is None)
check("/rotate/status: weekly.without carries the baseline and each account's replay",
      set(wk["without"]) == {"baseline", "accounts", "days", "no_5h"}
      and set(wk["without"]["accounts"]) == {"a", "b"})
R.HISTORY = []
R.WITHOUT_CACHE = None
check("/rotate/status: no rate gives the demand note",
      asyncio.run(R.rotate_status(type("Req", (), {"headers": {"tailscale-user-login": "x"}})()))
      ["weekly"]["demand"]["week_pct"] is None)
R.ACCOUNTS = {"a": {"name": "a", "priority": 2, "weekly_pacing": True, "final_window": "12h"},
              "b": {"name": "b"}}
R.STATE = {"active_account": "b", "events": [], "accounts": {
    "a": {"util_7d": 0.1, "reset_7d": time.time() + 5 * 3600}, "b": {"util_7d": 0.1}}}
accts = asyncio.run(R.rotate_status(type("Req", (), {"headers": {"tailscale-user-login": "x"}})()))["accounts"]
check("/rotate/status: final_window and in_final_window per account, priority unchanged",
      accts["a"]["final_window"] == "12h" and accts["a"]["in_final_window"] is True
      and accts["a"]["priority"] == 2
      and accts["b"]["final_window"] is None and accts["b"]["in_final_window"] is False)
R.PANEL_TAILNET = False
R.ACCOUNTS = {"a": {"name": "a"}}
check("cap_allowance with no extra arguments is unchanged",
      R.cap_allowance("a") == 1.0)

R.HISTORY_PATH = tmp / "usage_history.json"
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 0.4, "reset_7d": now + 3 * 86400}}}
R.HISTORY = [{"ts": now - 366 * 86400, "accounts": {"a": [0.1, old_a]}},
             {"ts": now - 300 * 86400, "accounts": {"a": [0.2, old_a]}}]
R.record_history(now)
check("history keeps a 300-day-old sample, prunes a 366-day-old one and saves the new one",
      [h["ts"] for h in R.HISTORY] == [now - 300 * 86400, round(now)]
      and json.loads(R.HISTORY_PATH.read_text()) == R.HISTORY)
R.record_history(now + 600)
R.record_history(now + 1801)  # stored ts is rounded
check("one sample per 30 min", len(R.HISTORY) == 3)

# a sample holds [util_7d, reset_7d, util_5h, reset_5h] per account, reset_5h null when unknown
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
r5 = now + 2 * H
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 0.4, "reset_7d": now + 3 * 86400, "util_5h": 0.62, "reset_5h": r5},
    "b": {"util_7d": 0.1, "reset_7d": now + 4 * 86400}}}
R.HISTORY = []
R.record_history(now)
sample = R.HISTORY[0]["accounts"]
check("a recorded sample holds four values per account, with 5h usage and reset from STATE",
      sample["a"] == [0.4, now + 3 * 86400, 0.62, r5])
check("...and a null reset_5h and 0 util_5h where STATE has no 5h window",
      sample["b"] == [0.1, now + 4 * 86400, 0.0, None]
      and json.loads(R.HISTORY_PATH.read_text())[0]["accounts"]["b"][3] is None)
R.STATE["accounts"]["a"]["reset_5h"] = now - 60  # that 5h window has passed: utilization reads 0
check("a passed 5h window is stored as 0 usage with its reset",
      R.weekly_snapshot()["a"][2:] == [0.0, now - 60])

# samples written before 5h was stored hold two elements and read as 5h unknown
check("entry_values pads a two-element entry with an unknown 5h",
      R.entry_values([0.3, 7]) == (0.3, 7, None, None)
      and R.entry_values([0.3, 7, 0.5, 9]) == (0.3, 7, 0.5, 9))
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 0.30, "reset_7d": new_a}, "b": {"util_7d": 0.30, "reset_7d": rb}}}
two = [{"ts": now - 30 * H, "accounts": {"a": [0.90, old_a], "b": [0.20, rb]}},
       {"ts": now - 20 * H, "accounts": {"a": [0.00, old_a], "b": [0.20, rb]}},
       {"ts": now - 10 * H, "accounts": {"a": [0.10, new_a], "b": [0.30, rb]}}]
mixed = [two[0], {"ts": two[1]["ts"], "accounts": {"a": [0.00, old_a, 0.7, now + H], "b": [0.20, rb, 0.1, None]}},
         two[2]]
R.HISTORY = two
want_series, want_out = R.weekly_series(now), R.weekly_outlook(now)
R.HISTORY = mixed
check("a history mixing two- and four-element entries gives the same weekly_series",
      R.weekly_series(now) == want_series and [p[1] for p in want_series] == [110, 20, 40, 60])
got = R.weekly_outlook(now)
check("...and the same outlook: rate, rate_calc, demand inputs and projection",
      got == want_out and got["rate_per_day"] == 32.0)

# the default chart draws the last 7 days, "30d" the last 30, "all" every retained sample
def aged(*days):
    return [{"ts": now - d * 86400, "accounts": {"a": [0.1, rb, 0, None], "b": [0.1, rb, 0, None]}}
            for d in days]


R.HISTORY = aged(200, 31, 8) + two
check("the default series drops a sample 8 days old and the older ones",
      R.weekly_outlook(now)["series"] == want_out["series"]
      and len(R.weekly_outlook(now)["series"]) == 4)
R.HISTORY = aged(6) + two
check("the default series keeps a sample 6 days old",
      len(R.weekly_outlook(now)["series"]) == 5 and R.weekly_outlook(now)["since"] == round(now - 6 * 86400))
R.HISTORY = aged(200, 31, 29) + two
r30, rall = R.weekly_outlook(now, "30d"), R.weekly_outlook(now, "all")
check("30d keeps a sample 29 days old and drops one 31 days old",
      len(r30["series"]) == 5 and r30["since"] == round(now - 29 * 86400) and r30["range"] == "30d")
check("all keeps a sample 200 days old",
      len(rall["series"]) == 7 and rall["since"] == round(now - 200 * 86400) and rall["range"] == "all")
check("the default outlook names its range 7d, 30d and all omit rate_calc",
      R.weekly_outlook(now)["range"] == "7d" and "rate_calc" in R.weekly_outlook(now)
      and "rate_calc" not in r30 and "rate_calc" not in rall)
R.RANGE_CACHE.clear()

# three samples 16, 22 and 28 days back, at the first sample's values, add no stretch to the rate
base = [{"ts": now - 30 * H, "accounts": {"a": [0.20, rb], "b": [0.20, rb]}},
        {"ts": now - 20 * H, "accounts": {"a": [0.30, rb], "b": [0.30, rb]}},
        {"ts": now - 10 * H, "accounts": {"a": [0.40, rb], "b": [0.40, rb]}}]
older = [{"ts": now - d * 86400, "accounts": {"a": [0.20, rb], "b": [0.20, rb]}} for d in (28, 22, 16)]
R.STATE["accounts"] = {"a": {"util_7d": 0.5, "reset_7d": rb}, "b": {"util_7d": 0.5, "reset_7d": rb}}
R.HISTORY = base
plain = R.weekly_outlook(now)
R.HISTORY = older + base
withold = R.weekly_outlook(now)
check("the rate fixture measures a rate", plain["rate_per_day"] is not None and plain["rate_per_day"] > 0)
check("samples older than 14 days leave rate_per_day, demand and rate_calc unchanged",
      withold["rate_per_day"] == plain["rate_per_day"] and withold["rate_calc"] == plain["rate_calc"]
      and R.weekly_demand(withold["rate_per_day"]) == R.weekly_demand(plain["rate_per_day"])
      and withold["rate_calc"]["history_days"] == R.RATE_HISTORY_DAYS == 14)
check("...while the 7d series holds neither and the 30d series holds them",
      len(withold["series"]) == len(plain["series"])
      and len(R.weekly_outlook(now, "30d")["series"]) == len(plain["series"]) + 3)
R.RANGE_CACHE.clear()

# --- weekly ranges: each range measures its own burn rate, for its chart only ---
# Stretches (weight 1 each, all available): E-F 10 h rise 20 and F-A 180 d less 10 h rise 0 (200
# and 20 days back), A-B 10 h rise 20, B-C 17 d less 10 h rise 0, C-D 10 h rise 20 (3 days back)
# and D-now 3 d less 10 h rise 0 (usage ends where D left it).
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
weekly_state(0.30, 0.30)
R.RANGE_CACHE.clear()


def pair(u):
    return {"a": [u, new_a], "b": [u, rb]}


recent_hist =[{"ts": now - 20 * 86400, "accounts": pair(0.10)},
               {"ts": now - 20 * 86400 + 10 * H, "accounts": pair(0.20)},
               {"ts": now - 3 * 86400, "accounts": pair(0.20)},
               {"ts": now - 3 * 86400 + 10 * H, "accounts": pair(0.30)}]
deep_hist = [{"ts": now - 200 * 86400, "accounts": pair(0.0)},
             {"ts": now - 200 * 86400 + 10 * H, "accounts": pair(0.10)}]
R.HISTORY = recent_hist
r7, r30 = R.weekly_outlook(now), R.weekly_outlook(now, "30d")
# 7d: only the stretches starting in the last 14 days (C-D and D-now): 20 / 3 days
check("7d keeps today's rate: 20 points over the 3 days since C, 6.7/day", r7["rate_per_day"] == 6.7)
check("30d is the plain average over every available stretch: 40 points in 20 days, 2.0/day",
      r30["rate_per_day"] == 2.0)
R.HISTORY = deep_hist + recent_hist
R.RANGE_CACHE.clear()
rall = R.weekly_outlook(now, "all")
check("all counts a rise 200 days back: 60 points in 200 days, 0.3/day", rall["rate_per_day"] == 0.3)
check("...while the 7d rate stays 6.7", R.weekly_outlook(now)["rate_per_day"] == 6.7)
R.HISTORY = recent_hist
R.RANGE_CACHE.clear()
r7, r30 = R.weekly_outlook(now), R.weekly_outlook(now, "30d")
for name, o in (("7d", r7), ("30d", r30), ("all", rall)):
    check(f"{name} projection ends at exactly now + 7.5 days, however long the range",
          o["projection"][-1][0] == round(now + R.PROJECT_DAYS * 86400) and R.PROJECT_DAYS == 7.5)
check("the 30d projection runs at its own rate, so it differs from the 7d one",
      r30["projection"] != r7["projection"]
      and r30["projection"][-1][1] < r7["projection"][-1][1])
check("the 30d outlook has a note-free rate and no eta", r30.get("note") is None and r30["eta"] is None)

# /rotate/status?weekly_range=30d: the range rate drives its own chart only
R.ACCOUNTS = {n: {"name": n} for n in "ab"}
R.PANEL_TAILNET = True
R.WITHOUT_CACHE = None


def status_of(**kw):
    return asyncio.run(R.rotate_status(type("Req", (), {"headers": {"tailscale-user-login": "x"}})(), **kw))


plain_status, ranged_status = status_of(), status_of(weekly_range="30d")
check("no weekly_range: no weekly.range, and weekly.series spans 7 days",
      "range" not in plain_status["weekly"] and plain_status["weekly"]["since"] == round(now - 3 * 86400)
      and plain_status["weekly"]["series"][0][0] == round(now - 3 * 86400))
rg = ranged_status["weekly"]["range"]
check("weekly_range=30d: weekly.range holds range 30d and its own keys",
      rg["range"] == "30d" and set(rg) == {"range", "since", "series", "projection", "rate_per_day",
                                          "eta", "back", "back_account", "capacity", "note"}
      and rg["rate_per_day"] == 2.0 and rg["since"] == round(now - 20 * 86400))
check("...and weekly.rate_per_day, demand and without keep the 7d values",
      ranged_status["weekly"]["rate_per_day"] == plain_status["weekly"]["rate_per_day"] == 6.7
      and ranged_status["weekly"]["demand"] == plain_status["weekly"]["demand"]
      and ranged_status["weekly"]["demand"]["week_pct"] == round(7 * 6.7, 1)
      and ranged_status["weekly"]["without"] == plain_status["weekly"]["without"]
      and ranged_status["weekly"]["series"] == plain_status["weekly"]["series"])
bad = status_of(weekly_range="90d")
check("weekly_range=90d is a 400 with the error text",
      bad.status_code == 400 and json.loads(bad.body) == {"error": "weekly_range must be 30d or all"})
check("weekly_range=all returns range all", status_of(weekly_range="all")["weekly"]["range"]["range"] == "all")

# thinning: 4,000 samples give an "all" series of at most 1,489 points, first sample to now
R.WITHOUT_CACHE = None
R.HISTORY = [{"ts": round(now) - (4000 - i) * R.SAMPLE_S, "accounts": pair(0.10)} for i in range(4000)]
R.RANGE_CACHE.clear()
big = R.weekly_outlook(now, "all")
check("4,000 samples thin to at most 1,489 points, first sample first and now last",
      len(big["series"]) <= 1489 and big["series"][0][0] == R.HISTORY[0]["ts"]
      and big["series"][-1][0] == round(now) and big["since"] == R.HISTORY[0]["ts"]
      and len(big["series"]) == len(range(0, 4000, 3)) + 1)
check("30d is not thinned at 1,441 points or fewer",
      len(R.weekly_outlook(now, "30d")["series"]) == len([s for s in R.HISTORY
                                                          if s["ts"] >= now - 30 * 86400]) + 1)

# the stored part is cached until a sample is recorded or the enabled accounts change
first_part = R.range_stored(now, "all")
view_was = R.view_samples
R.view_samples = lambda _now, days=R.VIEW_DAYS: 1 / 0
try:
    again = R.weekly_outlook(now, "all")
    raised = False
except ZeroDivisionError:
    raised = True
R.view_samples = view_was
check("a second all call with the history unchanged reads no samples",
      not raised and again == big and R.range_stored(now, "all") is first_part)
R.HISTORY.append({"ts": round(now) - 100, "accounts": pair(0.10)})
check("a new sample recomputes it", R.range_stored(now, "all") is not first_part)
second_part = R.range_stored(now, "all")
check("...and the same history again reuses it", R.range_stored(now, "all") is second_part)
R.ACCOUNTS["b"] = {"name": "b", "disabled": True}
check("a disabled account recomputes it, without that account's capacity",
      R.range_stored(now, "all") is not second_part and R.weekly_outlook(now, "all")["capacity"] == 100)
R.ACCOUNTS["b"] = {"name": "b"}
R.RANGE_CACHE.clear()
R.HISTORY = []
check("an empty history gives a series of just now and a rate note",
      len(R.weekly_outlook(now, "all")["series"]) == 1 and "not enough history" in R.weekly_outlook(now, "30d")["note"])

# --- month_usage: what the stretches starting in the last 30 days used and lost to limits ---
D = 86400
hard_was = R.HARD_LIMIT
R.HARD_LIMIT = 1.0
ra2, rb2 = now + 2 * D, now + 4 * D  # each account's second weekly window ends ahead
ra1, rb1 = ra2 - 7 * D, rb2 - 7 * D
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b", "weight": 0.5}}
R.STATE = {"active_account": "a", "events": [], "accounts": {
    "a": {"util_7d": 1.0, "reset_7d": ra2}, "b": {"util_7d": 1.0, "reset_7d": rb2}}}
# one sample every 5 days from 30 days back; a and b each reset once (after the 3rd sample)
a_rows = [(0.2, ra1, 0.0, None), (0.5, ra1, 1.0, None), (0.9, ra1, 1.0, None),
          (0.1, ra2, 0.99, None), (0.4, ra2, 1.0, None), (1.0, ra2, 0.0, None)]
b_rows = [(0.0, rb1, 0.0, None), (0.4, rb1, 0.0, None), (0.8, rb1, 0.0, None),
          (0.1, rb2, 0.0, None), (0.3, rb2, 0.0, None), (1.0, rb2)]  # last: written before 5h was stored
a_rows[1] = (0.5, ra1, 1.0, "future")  # 5h limit with the 5h window still ahead
a_rows[2] = (0.9, ra1, 1.0, "past")    # the 5h window had already reset: not at the limit
a_rows[4] = (0.4, ra2, 1.0, "future")
b_rows[2] = (0.8, rb1, 1.0, "future")


def month_entry(row, ts):
    if len(row) == 2 or row[3] is None:
        return list(row)
    return [*row[:3], ts + H if row[3] == "future" else ts - H]


R.HISTORY = [{"ts": now - (30 - 5 * k) * D, "accounts": {
    "a": month_entry(a_rows[k], now - (30 - 5 * k) * D), "b": month_entry(b_rows[k], now - (30 - 5 * k) * D)}}
    for k in range(6)]
m = R.month_usage(now)
# a rises 0.3 + 0.4 + 0.1 (the new window, in full) + 0.3 + 0.6 = 1.7; b rises 0.4 + 0.4
# + 0.1 + 0.2 + 0.7 = 1.8 at weight 0.5 = 0.9. Six 5-day stretches cover 30 days at the
# weights 1 + 0.5. Both are at 1.0 only in the last stretch (120 h), where a is at its
# weekly limit and b is too; a's 5h limit holds in the stretches of samples 1 and 4
# (sample 2's 5h reset had passed, sample 3 was under the limit), b's in sample 2.
check("month_usage on a two-account 30-day history: exact per-account figures",
      m["accounts"] == {"a": {"spent_pct": 170.0, "limited_7d_h": 120.0, "limited_5h_h": 240.0, "known_5h_h": 720.0},
                        "b": {"spent_pct": 90.0, "limited_7d_h": 120.0, "limited_5h_h": 120.0, "known_5h_h": 600.0}})
check("...and exact totals: spent, capacity 150 x 30 / 7, every account spent 120 h, 30 days",
      (m["spent_pct"], m["capacity_pct"], m["all_spent_h"], m["days"]) == (260.0, 642.9, 120.0, 30.0))
check("month_usage's spent equals weekly_series' final spent over the same samples",
      R.weekly_series(now)[-1][3] == m["spent_pct"])
R.HISTORY = [{"ts": now - 30.5 * D, "accounts": {"a": [0.2, ra1, 0.0, None], "b": [0.0, rb1, 0.0, None]}}] + R.HISTORY
check("a sample 30.5 days back is a baseline only: the same month figures",
      R.month_usage(now) == m)
R.HISTORY = []
check("month_usage is None with no stretch to count", R.month_usage(now) is None)

# a 10-day history: days 10.0; two-element samples count in spent but not in known_5h_h
R.ACCOUNTS = {"a": {"name": "a"}}
R.STATE = {"active_account": "a", "events": [], "accounts": {"a": {"util_7d": 0.7, "reset_7d": ra2}}}
R.HISTORY = [{"ts": now - 10 * D, "accounts": {"a": [0.2, ra2]}},
             {"ts": now - 5 * D, "accounts": {"a": [0.6, ra2, 0.0, None]}}]
m = R.month_usage(now)
check("a 10-day history reports days 10.0 and spent 0.4 + 0.1 = 50.0",
      m["days"] == 10.0 and m["spent_pct"] == m["accounts"]["a"]["spent_pct"] == 50.0)
check("...the two-element sample counts in spent but only the 5 days of the four-element one in known_5h_h",
      m["accounts"]["a"]["known_5h_h"] == 120.0 and m["accounts"]["a"]["limited_5h_h"] == 0.0
      and m["capacity_pct"] == round(100 * 10 / 7, 1))
R.HARD_LIMIT = hard_was
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
R.STATE = {"active_account": "a", "events": [], "accounts": {}}
R.HISTORY = []

# --- weekly_without: the month replayed with each account removed ---
R.HARD_LIMIT = 1.0
wres = {"a": now + 5 * D, "b": now + 6 * D, "c": now + 7 * D}  # a resets soonest: spent first
r5 = now + 100 * H
ZERO = {"all_spent_h": 0.0, "unserved_pct": 0.0}


def drop_fixture(rows):
    """rows: per account, its entry at now - 30 h, - 20 h, - 10 h and the one STATE holds now."""
    R.ACCOUNTS = {n: {"name": n} for n in rows}
    R.HISTORY = [{"ts": now - (30 - 10 * i) * H, "accounts": {n: r[i] for n, r in rows.items()}}
                 for i in range(3)]
    R.STATE = {"active_account": "a", "events": [], "accounts": {
        n: dict(zip(("util_7d", "reset_7d", "util_5h", "reset_5h"), r[3])) for n, r in rows.items()}}
    R.WITHOUT_CACHE = None


# Three accounts each rise 20 points per 10 h stretch: demand 60, 60, 60 = 180 of 300. Two
# accounts hold 200, so removing any one serves it all.
drop_fixture({n: [[0.0, wres[n]], [0.2, wres[n]], [0.4, wres[n]], [0.6, wres[n]]] for n in "abc"})
w = R.weekly_without(now, 48.0)
check("demand 180 fits two accounts' 200: baseline and every removal serve it all",
      w["baseline"] == ZERO and w["accounts"] == {"a": ZERO, "b": ZERO, "c": ZERO})
check("...the days replayed are the 30 h of stretches, and no account has 5h data",
      w["days"] == round(30 / 24, 1) and w["no_5h"] == ["a", "b", "c"])
# 25 points per account per stretch: demand 75, 75, 75 = 225. Without one account the other
# two take 75, then 25 + 50, then 50 and leave 25 unmet in the last 10 h stretch: 10 h x 25 /
# 75 = 3.3 h, and 25 / 225 = 11.1 %.
drop_fixture({n: [[0.0, wres[n]], [0.25, wres[n]], [0.5, wres[n]], [0.75, wres[n]]] for n in "abc"})
w = R.weekly_without(now, 48.0)
check("demand 225 needs all three: baseline 0, each removal leaves 25 unmet",
      w["baseline"] == ZERO and set(w["accounts"]) == {"a", "b", "c"}
      and all(v == {"all_spent_h": 3.3, "unserved_pct": 11.1} for v in w["accounts"].values()))

# 5h: a's 5h use rises 0.25 for every 0.05 of weekly use (k = 5), so one 5h window holds 20
# weighted points of its spending. b rises 5, 35 and 5 points beside a's 5, 5 and 5: demand
# 10, 40, 10 = 60, far under a's weekly 100. Baseline: a takes 20 and b 20 of the 40. Without
# b, a spends 20 of the 40 and 20 is unmet: 10 h x 20 / 40 = 5.0 h, and 20 / 60 = 33.3 %.
five = {"a": [[0.0, wres["a"], 0.0, r5], [0.05, wres["a"], 0.25, r5], [0.10, wres["a"], 0.5, r5],
              [0.15, wres["a"], 0.75, r5]],
        "b": [[0.0, wres["b"]], [0.05, wres["b"]], [0.40, wres["b"]], [0.45, wres["b"]]]}
drop_fixture(five)
w = R.weekly_without(now, 48.0)
check("a's 5h ceiling alone cannot carry the 40-point burst: removing b leaves 20 unmet",
      w["accounts"]["b"] == {"all_spent_h": 5.0, "unserved_pct": 33.3})
check("...baseline and removing a (b has no 5h ceiling) serve it all; b is listed in no_5h",
      w["baseline"] == ZERO and w["accounts"]["a"] == ZERO and w["no_5h"] == ["b"])
drop_fixture({"a": [e[:2] for e in five["a"]], "b": five["b"]})
w = R.weekly_without(now, 48.0)
check("the same history with two-element samples: no 5h ceiling, 0 everywhere, both in no_5h",
      w["baseline"] == ZERO and w["accounts"] == {"a": ZERO, "b": ZERO} and w["no_5h"] == ["a", "b"])

# Both accounts are at 100% for the last two stretches (nothing available, demand unobserved),
# so each is filled at the burn rate: 48 per day x 10 h = 20. The first stretch rises 40 + 40
# into the 40 + 40 left. Baseline: 40 unmet of 120 = 33.3 %, 20 h. Without a, b has 40 of 80
# in the first stretch: 40 + 20 + 20 unmet of 120 = 66.7 %, 10 + 10 + 5 = 25 h.
drop_fixture({n: [[0.6, wres[n]], [1.0, wres[n]], [1.0, wres[n]], [1.0, wres[n]]] for n in "ab"})
w = R.weekly_without(now, 48.0)
check("stretches with no account available are filled at the burn rate: exact unmet",
      w["baseline"] == {"all_spent_h": 20.0, "unserved_pct": 33.3}
      and w["accounts"]["a"] == w["accounts"]["b"] == {"all_spent_h": 25.0, "unserved_pct": 66.7})
R.WITHOUT_CACHE = None
check("with no burn rate the field holds only a note",
      R.weekly_without(now, None) == {"note": "not enough history with an account available yet"})

# cached on the last sample's ts: the same object until a new sample is recorded
drop_fixture({n: [[0.0, wres[n]], [0.25, wres[n]], [0.5, wres[n]], [0.75, wres[n]]] for n in "abc"})
first = R.weekly_without(now, 48.0)
check("a second call with no new sample returns the cached object",
      R.weekly_without(now, 48.0) is first)
R.HISTORY.append({"ts": now - 5 * H, "accounts": {n: [0.75, wres[n]] for n in "abc"}})
check("a newly recorded sample recomputes it", R.weekly_without(now, 48.0) is not first)
drop_fixture({n: [[0.0, wres[n]], [0.25, wres[n]], [0.5, wres[n]], [0.75, wres[n]]] for n in "abc"})
first = R.weekly_without(now, 48.0)
check("the same samples, accounts and rate return the cached object",
      R.weekly_without(now, 48.0) is first)
check("a changed burn rate recomputes it", R.weekly_without(now, 24.0) is not first)
second = R.weekly_without(now, 24.0)
R.ACCOUNTS["c"]["disabled"] = True
third = R.weekly_without(now, 24.0)
check("disabling an account recomputes it without that account",
      third is not second and set(second["accounts"]) == {"a", "b", "c"}
      and "c" not in third["accounts"])
check("...and the same set again returns the cached object", R.weekly_without(now, 24.0) is third)
# a failed run caches nothing: the interim note is not served on the next call
drop_fixture({n: [[0.0, wres[n]], [0.25, wres[n]], [0.5, wres[n]], [0.75, wres[n]]] for n in "abc"})
view_was = R.view_samples
R.view_samples = lambda _now: 1 / 0
try:
    R.weekly_without(now, 48.0)
    raised = False
except ZeroDivisionError:
    raised = True
R.view_samples = view_was
check("a failed compute raises and leaves the cache empty", raised and R.WITHOUT_CACHE is None)
check("the next call computes the replay, not an interim note", "baseline" in R.weekly_without(now, 48.0))
R.WITHOUT_CACHE = None

# --- sim_step: one stretch of the shared quota simulation ---
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
sim = {"a": [0.0, wres["a"], 0.0, None]}
takes, unmet = R.sim_step(sim, {"a": wres["a"]}, now, 30.0, {"a": 5.0})
check("k = 5, no cap, 5h use 0: demand 30 takes the 5h ceiling 1.0 / 5 = 20 and leaves 10 unmet",
      takes == {"a": 20.0} and unmet == 10.0)
check("...weekly use 0.2, 5h use 1.0 and a 5h window open to t + 5 h",
      sim["a"] == [0.2, wres["a"], 1.0, now + 5 * 3600])
sim = {"a": [0.0, wres["a"], 0.0, None], "b": [0.0, wres["b"], 0.0, None]}
takes, unmet = R.sim_step(sim, {"a": wres["a"], "b": wres["b"]}, now, 30.0, {"a": 5.0})
check("a second account with room takes the 10 the first could not (b has no k: no 5h ceiling)",
      takes == {"a": 20.0, "b": 10.0} and unmet == 0.0 and sim["b"] == [0.1, wres["b"], 0.0, None])
takes, unmet = R.sim_step(sim, {"a": wres["a"], "b": wres["b"]}, now + 3600, 30.0, {"a": 5.0})
check("while a's 5h window is open it has no room: b takes its 30 and a stays at 0.2",
      takes == {"a": 0.0, "b": 30.0} and unmet == 0.0 and sim["a"][0] == 0.2)
takes, _ = R.sim_step(sim, {"a": wres["a"], "b": wres["b"]}, now + 5 * 3600, 5.0, {"a": 5.0})
check("at the window's end a's 5h use resets to 0 and it takes again, soonest reset first",
      takes == {"a": 5.0, "b": 0.0} and sim["a"][2] == 0.25
      and sim["a"][3] == now + 10 * 3600)
sim = {"a": [0.9, wres["a"], 0.0, None]}
R.sim_step(sim, {"a": wres["a"] + 7 * D}, now, 0.0, {})
check("a reset more than 3600 s later rolls weekly use to 0 and keeps the later reset",
      sim["a"][0] == 0.0 and sim["a"][1] == wres["a"] + 7 * D)
R.HARD_LIMIT = hard_was
R.ACCOUNTS = {"a": {"name": "a"}, "b": {"name": "b"}}
R.STATE = {"active_account": "a", "events": [], "accounts": {}}
R.HISTORY = []

# an unreadable or invalid history file is ignored with a warning naming it
for label, content in (("invalid JSON", "{not json"), ("a non-UTF-8 file", b"\xff\xfe\x00")):
    if isinstance(content, bytes):
        R.HISTORY_PATH.write_bytes(content)
    else:
        R.HISTORY_PATH.write_text(content)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        got = R.load_history()
    check(f"load_history on {label} returns [] and the warning names the file",
          got == [] and str(R.HISTORY_PATH) in err.getvalue() and "warning" in err.getvalue())
R.HISTORY_PATH.write_text('{"ts": 1}')
check("load_history on JSON that is not a list returns []", R.load_history() == [])
R.HISTORY_PATH.unlink()
check("load_history with no file returns [] quietly", R.load_history() == [])

# --- device/model totals: 7 d, 30 d, all time, trend; backfill from the audit logs ---
import datetime as dt
today = dt.date.today()


def iso(n):
    return (today - dt.timedelta(days=n)).isoformat()


def empty_rollup():
    return {"days": {}, "total": {"device": {}, "model": {}, "account": {}}, "since": None,
            "account_since": None}


use = {"input_tokens": 1_000_000, "output_tokens": 10}
R.ROLLUP = empty_rollup()
R.roll_up({"device": "laptop", "model": "claude-opus-5", "account": "a", "usage": use}, iso(0))
R.roll_up({"device": "laptop", "model": "claude-opus-5", "account": "a", "usage": use}, iso(0))
R.roll_up({"device": "old-box", "model": {"bad": 1}, "usage": use}, iso(8))
per = R.usage_periods()
check("7 d covers today and the 6 days before",
      per["7d"]["device"]["laptop"]["requests"] == 2 and "old-box" not in per["7d"]["device"])
check("30 d and all time include older days",
      per["30d"]["device"]["old-box"]["requests"] == 1 and per["all"]["device"]["old-box"]["requests"] == 1)
check("non-string models fold into '?'", "?" in per["all"]["model"])
check("trend is 30 daily costs ending today", len(per["trend"]["laptop"]) == 30
      and per["trend"]["laptop"][-1] == 10.0 and per["trend"]["old-box"][-9] == 5.0)
check("since is the oldest day seen", per["since"] == iso(8))
check("account totals land in 7 d, 30 d and all time",
      per["7d"]["account"]["a"]["requests"] == 2 and per["30d"]["account"]["a"]["requests"] == 2
      and per["all"]["account"]["a"]["requests"] == 2)
check("a record with no account folds into '?', outside 7 d when old",
      per["all"]["account"]["?"]["requests"] == 1 and per["30d"]["account"]["?"]["requests"] == 1
      and "?" not in per["7d"]["account"])
check("account_since is the oldest day an account was rolled up", per["account_since"] == iso(8))

# A file written before the account kind: totals and days lack it.
old_b = {"requests": 4, "input_tokens": 0, "output_tokens": 0, "cache_read": 0,
         "cache_write": 0, "cost_usd": 1.0}
R.ROLLUP = {"days": {iso(2): {"device": {"laptop": dict(old_b)}, "model": {"m": dict(old_b)}}},
            "total": {"device": {"laptop": dict(old_b)}, "model": {"m": dict(old_b)}},
            "since": iso(2)}
old_per = R.usage_periods()
check("an old-shape file reads with empty account totals",
      old_per["all"]["account"] == {} and old_per["7d"]["account"] == {}
      and old_per["account_since"] is None)
R.audit({"device": "laptop", "model": "claude-opus-5", "account": "a", "usage": use})
new_per = R.usage_periods()
check("an old-shape file takes a new audit record and starts account history today",
      new_per["account_since"] == iso(0) and new_per["all"]["account"]["a"]["requests"] == 1
      and new_per["7d"]["account"]["a"]["requests"] == 1)
check("its device and model totals only gain the new record",
      new_per["all"]["device"]["laptop"]["requests"] == 5 and new_per["all"]["model"]["m"]["requests"] == 4
      and new_per["all"]["model"]["claude-opus-5"]["requests"] == 1 and new_per["since"] == iso(2))

R.AUDIT_PATH, R.USAGE_PATH = tmp / "backfill.jsonl", tmp / "device_usage.json"


def line(day, dev):
    return json.dumps({"ts": f"{day}T10:00:00+0000", "device": dev, "model": "claude-sonnet-5",
                       "usage": use}) + "\n"


Path(f"{R.AUDIT_PATH}.1").write_text(line(iso(40), "gone-box") + "not json\n")
R.AUDIT_PATH.write_text(line(iso(0), "laptop"))
R.ROLLUP = empty_rollup()
R.load_rollup()
check("first start rebuilds totals from the rotated copy and the current log",
      R.ROLLUP["total"]["device"]["gone-box"]["requests"] == 1
      and R.ROLLUP["total"]["device"]["laptop"]["requests"] == 1 and R.ROLLUP["since"] == iso(40))
R.save_rollup()
saved = json.loads(R.USAGE_PATH.read_text())
check("saved totals keep all time but only 31 days of daily buckets",
      iso(40) not in saved["days"] and saved["total"]["device"]["gone-box"]["requests"] == 1)
R.ROLLUP = empty_rollup()
R.load_rollup()
check("an existing file is loaded, not rebuilt", R.ROLLUP == saved)
R.audit({"device": "laptop", "model": "claude-sonnet-5", "usage": use})
check("every audited request is added", R.ROLLUP["total"]["device"]["laptop"]["requests"] == 2)

# --- audit tail edges: ageing out, bad lines, a mid-line tail; rollup rebuild ---
from collections import deque


def fresh_cache(path):
    R.AUDIT_PATH = path
    R._AUDIT_CACHE.clear()
    R._AUDIT_CACHE.update(offset=0, records=deque(), sig=b"", bytes=0, limited_until=0)


def jline(r):
    return json.dumps(r) + "\n"


fresh_cache(tmp / "model_devices.jsonl")
R.AUDIT_PATH.write_text("".join(jline(r) for r in [
    rec(now - 60, "laptop", "claude-sonnet-5", "a", inp=10, out=1), rec(now - 50, "laptop", "claude-sonnet-5", "a", inp=20, out=2),
    rec(now - 40, "ci-box", "claude-sonnet-5", "a", inp=5, out=3), rec(now - 30, "ci-box", "claude-haiku-4-5", "a"),
    {**rec(now - 20, "laptop", "x", "a", inp=7), "model": ["not", "a", "string"]},
    rec(now - 90000, "gone-box", "claude-sonnet-5", "a", inp=999)]))
agg_md = R.aggregate_audit()
md = agg_md["model_devices"]
check("model_devices holds a usage bucket per model per device, within 24 h",
      set(md["claude-sonnet-5"]) == {"laptop", "ci-box"} and set(md["claude-haiku-4-5"]) == {"ci-box"}
      and md["claude-sonnet-5"]["laptop"]["requests"] == 2 and md["claude-sonnet-5"]["ci-box"]["requests"] == 1
      and md["claude-sonnet-5"]["laptop"]["input_tokens"] == 30 and md["claude-sonnet-5"]["laptop"]["output_tokens"] == 3
      and md["claude-sonnet-5"]["ci-box"]["input_tokens"] == 5 and md["claude-sonnet-5"]["ci-box"]["output_tokens"] == 3
      and md["claude-sonnet-5"]["laptop"]["cost_usd"] > md["claude-sonnet-5"]["ci-box"]["cost_usd"] > 0
      and md["claude-haiku-4-5"]["ci-box"]["requests"] == 1)
check("model_devices buckets add up to the by_model bucket",
      sum(b["requests"] for b in md["claude-sonnet-5"].values()) == agg_md["by_model"]["claude-sonnet-5"]["requests"])
check("a non-string model folds into '?' in model_devices",
      set(md["?"]) == {"laptop"} and md["?"]["laptop"]["requests"] == 1 and md["?"]["laptop"]["input_tokens"] == 7)

fresh_cache(tmp / "ageing.jsonl")
t_old, t_new = now - 3600, now + 25 * 3600 - 600
old_lines = jline(rec(t_old, "laptop", "claude-haiku-4-5", "a", inp=5)) \
    + jline(rec(t_old + 60, "laptop", "claude-haiku-4-5", "a", inp=6))
R.AUDIT_PATH.write_text(old_lines)
check("both records are cached while they are fresh",
      R.aggregate_audit()["by_device"]["laptop"]["requests"] == 2
      and len(R._AUDIT_CACHE["records"]) == 2 and R._AUDIT_CACHE["bytes"] == len(old_lines))
new_line = jline(rec(t_new, "laptop", "claude-haiku-4-5", "a", inp=7))
with R.AUDIT_PATH.open("a") as f:
    f.write(new_line)
_real_time = time.time
time.time = lambda: now + 25 * 3600
try:
    agg = R.aggregate_audit()
finally:
    time.time = _real_time
check("25 h later the old records are dropped from the cache and the totals",
      [r["usage"]["input_tokens"] for r in R._AUDIT_CACHE["records"]] == [7]
      and agg["by_device"]["laptop"]["requests"] == 1 and agg["by_device"]["laptop"]["input_tokens"] == 7)
check("...and their bytes are subtracted from the cached total",
      R._AUDIT_CACHE["bytes"] == len(new_line) and agg["retained_records"] == 1)

for label, bad in (("a JSON line that is not an object", "[1, 2, 3]\n"),
                   ("a line whose ts does not parse", jline({"ts": "yesterday-ish", "device": "laptop"})),
                   ("a line whose ts is not a string", jline({"ts": 12345, "device": "laptop"}))):
    fresh_cache(tmp / "badline.jsonl")
    R.AUDIT_PATH.write_text(jline(rec(now - 60, "laptop", "claude-haiku-4-5", "a", inp=1)) + bad)
    agg = R.aggregate_audit()
    check(f"{label} is skipped and not counted", agg["by_device"]["laptop"]["requests"] == 1
          and len(R._AUDIT_CACHE["records"]) == 1)
    check(f"{label} marks the history as partial for a day",
          agg["history_limited"] is True and abs(R._AUDIT_CACHE["limited_until"] - (now + 86400)) < 5)

fresh_cache(tmp / "midline.jsonl")
R.AUDIT_PATH.write_text("x" * 500)  # one oversized fragment, no newline anywhere
real_bytes = R.AUDIT_CACHE_BYTES
R.AUDIT_CACHE_BYTES = 100
try:
    R._tail_audit()
finally:
    R.AUDIT_CACHE_BYTES = real_bytes
check("a tail that starts mid-line with no newline moves the offset over the fragment",
      R._AUDIT_CACHE["offset"] == R.AUDIT_PATH.stat().st_size == 500)
check("...and caches nothing, flagging the history as partial",
      len(R._AUDIT_CACHE["records"]) == 0 and R._AUDIT_CACHE["bytes"] == 0
      and R._AUDIT_CACHE["limited_until"] > now)

# an unreadable or invalid rollup file is rebuilt from the audit log with a warning
R.AUDIT_PATH, R.USAGE_PATH = tmp / "rebuild.jsonl", tmp / "rebuild_usage.json"
audited = [rec(now - 60, "laptop", "claude-opus-5", "a", inp=100, out=5),
           rec(now - 120, "ci-box", "claude-haiku-4-5", "b", inp=200, out=7)]
R.AUDIT_PATH.write_text("".join(jline(r) for r in audited))
R.ROLLUP = empty_rollup()
for r in audited:
    R.roll_up(r, r["ts"][:10])
expected = json.loads(json.dumps(R.ROLLUP))
for label, setup in (("invalid JSON", lambda: R.USAGE_PATH.write_text("{truncated")),
                     ("an unreadable path", lambda: R.USAGE_PATH.mkdir())):
    if R.USAGE_PATH.is_dir():
        R.USAGE_PATH.rmdir()
    elif R.USAGE_PATH.exists():
        R.USAGE_PATH.unlink()
    setup()
    R.ROLLUP = empty_rollup()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        R.load_rollup()
    check(f"rollup file with {label}: a warning says it is rebuilding from the audit log",
          f"warning: rebuilding {R.USAGE_PATH} from the audit log" in err.getvalue())
    check(f"rollup file with {label}: the rollup equals one rebuilt from the audit records",
          R.ROLLUP == expected and R.ROLLUP["total"]["device"]["laptop"]["requests"] == 1)

print(f"\nall {PASS} checks passed")
