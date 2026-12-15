"""compose(category, merchant, trigger, customer) -> message dict.

Two layers:
  1. A deterministic, fact-grounded template composer for every trigger kind
     (works with NO API key, never hallucinates, always < 1 ms).
  2. An optional LLM layer that rewrites the template draft into a sharper
     message. Its output is validated (numbers must exist in the contexts,
     no taboo words, correct CTA shape, no fluff openers); on any failure we
     fall back to the template draft.

Returned dict keys: body, cta, send_as, suppression_key, rationale,
template_name, template_params.
"""
import hashlib
import json
import re
from datetime import datetime

import llm

CTAS = {"open_ended", "binary_yes_no", "binary_confirm_cancel", "multi_choice_slot", "none"}
_CACHE: dict = {}


# --------------------------------------------------------------------------- helpers
def _pretty(s) -> str:
    return re.sub(r"[_\-]+", " ", str(s or "")).strip()


def _num(n) -> str:
    try:
        return f"{int(round(float(n))):,}"
    except Exception:
        return str(n)


def _pct(x) -> str:
    try:
        return f"{abs(round(float(x) * 100))}%"
    except Exception:
        return str(x)


def _dt(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except Exception:
        return None


def _date(iso) -> str:
    d = _dt(iso)
    return f"{d.day} {d.strftime('%b')}" if d else str(iso or "")


def _slot_label(slot) -> str:
    if isinstance(slot, dict):
        if slot.get("label"):
            return slot["label"]
        d = _dt(slot.get("iso"))
        if d:
            h = d.hour % 12 or 12
            ap = "am" if d.hour < 12 else "pm"
            return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}, {h}{ap}"
    return str(slot)


def _first_sentences(s, n=1) -> str:
    s = re.sub(r"\b(Dr|Mr|Mrs|Ms|Prof|St|vs|No)\.", lambda m: m.group(1) + "\u2024", (s or "").strip())
    parts = re.split(r"(?<=[.!?])\s+", s)
    return " ".join(parts[:n]).strip().replace("\u2024", ".")


def _digest_item(cat, item_id):
    for d in cat.get("digest", []) or []:
        if d.get("id") == item_id:
            return d
    return None


def grounded_numbers(blob: str) -> set:
    """Every number token that appears in `blob`, plus percent forms of fractions (0.38 -> 38)."""
    blob = blob.replace(",", "")
    known = set(re.findall(r"\d[\d,]*\.?\d*", blob))
    known = {k.strip(".") for k in known}
    for f in re.findall(r"-?\d+\.\d+", blob):
        try:
            v = float(f)
            if abs(v) <= 5:
                known.add(str(abs(round(v * 100))))
                known.add(str(abs(round(v * 100, 1))))
        except ValueError:
            pass
    return known


def _trend_hook(x) -> str:
    for ts in x.cat.get("trend_signals", []) or []:
        q, d = ts.get("query"), ts.get("delta_yoy")
        if q and isinstance(d, (int, float)) and d >= 0.15:
            return f"Searches for “{q}” are up {_pct(d)} YoY in your category."
    return ""


def _stale_note(x) -> str:
    for sg in x.m.get("signals", []) or []:
        if str(sg).startswith("stale_posts") and ":" in str(sg):
            return f"Your last Google post was {str(sg).split(':')[1]} ago."
    return ""


def _latest(cat, kinds):
    items = [d for d in (cat.get("digest") or []) if d.get("kind") in kinds]
    return items[-1] if items else ((cat.get("digest") or [{}])[-1])


class X:
    """Bundle of everything a template needs."""

    def __init__(self, cat, m, t, c):
        self.cat, self.m, self.t, self.c = cat or {}, m or {}, t or {}, c
        self.slug = self.m.get("category_slug") or self.cat.get("slug", "")
        self.ident = self.m.get("identity", {})
        self.name = self.ident.get("name", "your business")
        self.perf = self.m.get("performance", {}) or {}
        self.agg = self.m.get("customer_aggregate", {}) or {}
        self.peer = self.cat.get("peer_stats", {}) or {}
        self.p = self.t.get("payload", {}) or {}
        self.placeholder = bool(self.p.get("placeholder"))
        self.kind = self.t.get("kind", "")
        langs = self.ident.get("languages", []) or []
        self.mix = ("hi" in langs) and self.slug != "dentists"
        owner = (self.ident.get("owner_first_name") or "").strip()
        if self.slug == "dentists":
            self.sal = owner if owner.lower().startswith("dr") else f"Dr. {owner}" if owner else "Doctor"
        else:
            self.sal = owner or self.name

    # offers
    def active_offer(self):
        for o in self.m.get("offers", []) or []:
            if o.get("status") == "active":
                return o.get("title")
        return None

    def catalog_offer(self):
        for o in self.cat.get("offer_catalog", []) or []:
            if o.get("type") == "service_at_price" and o.get("audience") == "new_user":
                return o.get("title")
        for o in self.cat.get("offer_catalog", []) or []:
            return o.get("title")
        return None

    def offer(self):
        return self.active_offer() or self.catalog_offer()

    def lapsed(self):
        for k, v in self.agg.items():
            if k.startswith("lapsed") and isinstance(v, (int, float)):
                return int(v)
        return None

    def pick(self, en, hi):
        return hi if self.mix else en


# --------------------------------------------------------------------------- merchant-facing templates
def t_research_digest(x: X):
    it = _digest_item(x.cat, x.p.get("top_item_id")) or _latest(x.cat, {"research", "trend", "tech"})
    n = it.get("trial_n")
    head = it.get("title", "a new item")
    src = it.get("source", "")
    core = f"{x.sal}, {src} — {head}"
    if n:
        core = f"{x.sal}, {src}: {_num(n)}-patient study — {head}"
    core += ". " + _first_sentences(it.get("summary", ""), 2)
    seg = str(it.get("patient_segment", ""))
    hr = x.agg.get("high_risk_adult_count")
    if hr and "high_risk" in seg:
        core += f" That maps to your {_num(hr)} high-risk adult patients."
    elif it.get("actionable"):
        core += f" {it['actionable']}."
    ask = x.pick("Want me to pull the abstract and draft a patient-ed WhatsApp you can share?",
                 "Abstract nikaal ke ek patient-ed WhatsApp draft bana doon jo aap share kar sako?")
    return core, ask, "open_ended", "External digest item cited with source + numbers; tied to merchant's own cohort; curiosity + effort-externalization CTA."


def t_regulation_change(x: X):
    it = _digest_item(x.cat, x.p.get("top_item_id")) or _latest(x.cat, {"compliance"})
    dl = x.p.get("deadline_iso")
    core = f"{x.sal}, heads-up: {it.get('title', 'a regulation change')} ({it.get('source', '')})."
    if it.get("summary"):
        core += " " + _first_sentences(it["summary"], 2)
    if dl and "effective" not in (it.get("title", "") + it.get("summary", "")).lower():
        core += f" Effective {_date(dl)}."
    if it.get("actionable"):
        core += f" {it['actionable']}."
    ask = "Want me to draft a one-page compliance checklist for your SOP file? Reply YES."
    return core, ask, "binary_yes_no", "Compliance deadline = urgent, loss-averse trigger; concrete deliverable offered."


def t_cde_opportunity(x: X):
    it = _digest_item(x.cat, x.p.get("digest_item_id")) or _latest(x.cat, {"cde"})
    fee = x.p.get("fee")
    core = f"{x.sal}, {it.get('title', 'a CDE session')} — {it.get('source', '')}"
    if it.get("date"):
        core += f", {_date(it['date'])}"
    core += "."
    cr = x.p.get("credits") or it.get("credits")
    if cr:
        core += f" {cr} CDE credits."
    if it.get("actionable"):
        core += f" {it['actionable']}."
    elif fee:
        core += f" Fee: {_pretty(fee)}."
    return core, "Want me to save the registration link and add it to your calendar? Reply YES.", "binary_yes_no", "Low-effort professional-development nudge with date, credits, fee."


def t_perf_dip(x: X):
    d7 = x.perf.get("delta_7d", {}) or {}
    metric = x.p.get("metric")
    delta = x.p.get("delta_pct")
    if metric is None or x.placeholder:
        metric = min(("calls", "views"), key=lambda k: d7.get(f"{k}_pct", 0))
        delta = d7.get(f"{metric}_pct")
    window = x.p.get("window", "7d")
    if x.placeholder and (delta is None or delta >= 0):
        pc, vc = x.peer.get("avg_calls_30d"), x.perf.get("calls")
        o, lp = x.offer(), x.lapsed()
        if pc and vc is not None and vc < pc:
            core = (f"{x.sal}, your listing is converting below peers: {_num(vc)} calls in 30 days vs a peer average of {_num(pc)}"
                    f" (from {_num(x.perf.get('views'))} views).")
            ask = f"Want me to push “{o}” via a Google post today to close that gap? Reply YES." if o else "Want me to draft a Google post to close that gap? Reply YES."
            return core, ask, "binary_yes_no", "Trigger carried no dip figures and the 7d trend is flat/up, so the message uses the verified gap to peer average instead of claiming a drop."
    core = f"{x.sal}, your {metric} are down {_pct(delta)} over the last {window}"
    if x.p.get("vs_baseline") is not None:
        core += f" (baseline {x.p['vs_baseline']})"
    core += f". 30-day snapshot: {_num(x.perf.get('views'))} views, {_num(x.perf.get('calls'))} calls, {_num(x.perf.get('directions'))} directions"
    pc = x.peer.get("avg_calls_30d")
    if pc:
        core += f"; peers average {_num(pc)} calls."
    else:
        core += "."
    st = _stale_note(x)
    if st:
        core += " " + st
    o, lp = x.offer(), x.lapsed()
    tgt = f" and WhatsApp your {_num(lp)} lapsed customers" if lp else ""
    ask = f"Want me to push “{o}” via a Google post{tgt} today? Reply YES." if o else "Want me to draft a recovery post for today? Reply YES."
    return core, ask, "binary_yes_no", "Internal perf dip anchored on exact % + peer benchmark; loss aversion; one-tap action."


def t_perf_spike(x: X):
    d7 = x.perf.get("delta_7d", {}) or {}
    metric = x.p.get("metric")
    delta = x.p.get("delta_pct")
    if metric is None or x.placeholder:
        metric = max(("calls", "views"), key=lambda k: d7.get(f"{k}_pct", 0))
        delta = d7.get(f"{metric}_pct")
    if x.placeholder:
        core = (f"{x.sal}, steady uptick this week: calls {'+' if d7.get('calls_pct', 0) >= 0 else '−'}{_pct(d7.get('calls_pct'))}, "
                f"views {'+' if d7.get('views_pct', 0) >= 0 else '−'}{_pct(d7.get('views_pct'))} vs last week.")
        return core, "Want me to draft a follow-up post to keep this momentum going? Reply YES.", "binary_yes_no", "Positive 7d trend using exact deltas from the merchant snapshot."
    core = f"{x.sal}, good news — your {metric} are up {_pct(delta)} over the last {x.p.get('window', '7d')}"
    if x.p.get("vs_baseline") is not None:
        core += f" (baseline {x.p['vs_baseline']})"
    if x.p.get("likely_driver"):
        core += f", likely from your {_pretty(x.p['likely_driver'])}"
    core += "."
    ask = "Want me to draft a follow-up post to ride this momentum? Reply YES."
    return core, ask, "binary_yes_no", "Positive spike: reciprocity + momentum; asks to double down on the likely driver."


def t_seasonal_perf_dip(x: X):
    note = _pretty(x.p.get("season_note"))
    core = f"{x.sal}, {x.p.get('metric', 'views')} are down {_pct(x.p.get('delta_pct'))} in the last {x.p.get('window', '7d')} — "
    core += f"this is the expected {note} dip, not something you did wrong." if x.p.get("is_expected_seasonal") else "worth a look."
    seas = next((d for d in x.cat.get("digest", []) if d.get("kind") == "seasonal"), None)
    if seas:
        core += f" {_first_sentences(seas.get('summary', ''), 1)}"
    ask = "Want me to draft a retention push for your existing members instead of paid acquisition? Reply YES."
    return core, ask, "binary_yes_no", "Reframes a scary-looking dip as seasonal using category digest; redirects effort to retention."


def t_renewal_due(x: X):
    sub = x.m.get("subscription", {}) or {}
    days = x.p.get("days_remaining", sub.get("days_remaining"))
    plan = x.p.get("plan", sub.get("plan"))
    amt = x.p.get("renewal_amount")
    core = f"{x.sal}, your {plan} plan has {days} days left"
    core += f" (renewal ₹{_num(amt)})." if amt else "."
    core += f" Last 30 days on your profile: {_num(x.perf.get('views'))} views, {_num(x.perf.get('calls'))} calls, {_num(x.perf.get('directions'))} directions."
    ask = "Want me to send the renewal link so there's no gap in visibility? Reply YES."
    return core, ask, "binary_yes_no", "Renewal framed with the merchant's own 30d results (value proof) and a no-gap loss-aversion hook."


def t_festival_upcoming(x: X):
    fest = x.p.get("festival")
    if fest:
        core = f"{x.sal}, {fest} is on {_date(x.p.get('date'))}." if x.p.get("date") else f"{x.sal}, {fest} is coming up."
    else:
        core = f"{x.sal}, festive-season footfall is around the corner."
    o = x.offer()
    if o:
        core += f" Your “{o}” is the natural festive hook."
    ask = f"Want me to draft the {fest or 'festive'} post + WhatsApp broadcast with that offer? Reply YES."
    return core, ask, "binary_yes_no", "Festival trigger with a ready-made offer from the merchant's own catalog."


def t_category_seasonal(x: X):
    trends = []
    for s in x.p.get("trends", []) or []:
        mm = re.match(r"(.+?)_demand_([+-]\d+)", s)
        trends.append(f"{mm.group(1).replace('_', ' ')} {mm.group(2).replace('-', '−')}%" if mm else _pretty(s))
    core = f"{x.sal}, {_pretty(x.p.get('season', 'this season'))} demand shift: " + ", ".join(trends) + "."
    ask = "Want me to turn this into a shelf-reorder list for the week? Reply YES." if x.p.get("shelf_action_recommended", True) else "Want me to draft a counter display note?"
    return core, ask, "binary_yes_no", "Seasonal demand numbers from the trigger payload; concrete shelf action."


def t_ipl_match_today(x: X):
    d = _dt(x.p.get("match_time_iso"))
    when = ""
    if d:
        when = f", {d.hour % 12 or 12}{':%02d' % d.minute if d.minute else ''}{'am' if d.hour < 12 else 'pm'}"
    core = f"{x.sal}, {x.p.get('match', 'an IPL match')} at {x.p.get('venue', 'the stadium')} today{when}."
    o = x.offer()
    core += f" Match nights pull delivery/orders — your “{o}” can be the hook." if o else " Match nights pull delivery and orders."
    ask = "Want me to draft a match-night combo post + WhatsApp before kickoff? Reply YES."
    return core, ask, "binary_yes_no", "Time-boxed external event with exact fixture; offer from merchant's catalog."


def t_competitor_opened(x: X):
    nm = x.p.get("competitor_name")
    dist = x.p.get("distance_km")
    core = f"{x.sal}, "
    core += f"{nm} opened {dist} km from you" if nm and dist else "a new competitor listing appeared near you"
    if x.p.get("opened_date"):
        core += f" on {_date(x.p['opened_date'])}"
    if x.p.get("their_offer"):
        core += f", listing “{x.p['their_offer']}”"
    core += "."
    o = x.active_offer()
    if o:
        core += f" Your live offer: “{o}”."
    pos = next((r for r in x.m.get("review_themes", []) if r.get("sentiment") == "pos"), None)
    if pos:
        what = f"“{pos['common_quote']}”" if pos.get("common_quote") else f"your {_pretty(pos.get('theme'))}"
        core += f" {pos.get('occurrences_30d')} reviews this month praise {what} — don't race to the bottom on price."
    ask = "Want me to draft a post that leads with that strength instead? Reply YES."
    return core, ask, "binary_yes_no", "Competitor event grounded in payload facts; counter-positioning from the merchant's own positive review theme."


def t_milestone_reached(x: X):
    now, ms = x.p.get("value_now"), x.p.get("milestone_value")
    if now and ms:
        label = "reviews" if "review" in str(x.p.get("metric", "review")) else _pretty(x.p.get("metric"))
        core = f"{x.sal}, you're at {now} {label} — just {ms - now} away from {ms}."
        ask = "Want me to send a review-request WhatsApp to your recent customers to cross it this week? Reply YES."
        return core, ask, "binary_yes_no", "Imminent milestone: goal-gradient + exact gap."
    core = f"{x.sal}, quick check-in: {_num(x.perf.get('views'))} views and {_num(x.perf.get('calls'))} calls on your profile in the last 30 days."
    ask = "Want me to draft a thank-you post for your regulars? Reply YES."
    return core, ask, "binary_yes_no", "Trigger payload lacked milestone numbers, so message anchors only on verified 30d performance (no invented figures)."


def t_review_theme_emerged(x: X):
    th = x.p.get("theme")
    occ, quote, trend = x.p.get("occurrences_30d"), x.p.get("common_quote"), x.p.get("trend")
    positive = False
    if not th:
        themes = x.m.get("review_themes", []) or []
        neg = [r for r in themes if r.get("sentiment") == "neg"]
        pos = [r for r in themes if r.get("sentiment") == "pos"]
        pick = (neg or pos or [None])[0]
        if pick is None:
            return t_generic_merchant(x)
        th, occ, quote, positive = pick["theme"], pick.get("occurrences_30d"), pick.get("common_quote"), pick is not (neg[0] if neg else None)
    x.positive = positive
    if positive:
        core = f"{x.sal}, {occ} reviews in the last 30 days praise your {_pretty(th)}"
        core += f" — e.g. “{quote}”." if quote else "."
        ask = "Want me to turn that into a Google post so new customers see it? Reply YES."
        return core, ask, "binary_yes_no", "Positive review theme with exact count: social proof turned into a ready-to-post asset."
    core = f"{x.sal}, {occ} reviews in the last 30 days mention {_pretty(th)}"
    core += f" ({trend})" if trend else ""
    core += f" — e.g. “{quote}”." if quote else "."
    ask = "Want me to draft a polite public reply + a quick fix note for your team? Reply YES."
    return core, ask, "binary_yes_no", "Review theme with count + verbatim customer quote from context; actionable reply draft."


def t_curious_ask_due(x: X):
    qs = {
        "dentists": "which procedure are patients asking about most this week?",
        "salons": "which service is in highest demand this week?",
        "restaurants": "which dish is flying out the most this week?",
        "gyms": "what are members asking for most right now — classes, timings or trainers?",
        "pharmacies": "which category of medicines is moving fastest this week?",
    }
    q = qs.get(x.slug, "what is your most-asked service this week?")
    th = _trend_hook(x)
    core = f"{x.sal}, {th} Quick one — {q}" if th else f"{x.sal}, quick one — {q}"
    ask = "Reply in a line and I'll turn it into a Google post + offer idea for you."
    return core, ask, "open_ended", "Asking-the-merchant lever + reciprocity (their answer becomes a ready post); no pressure CTA."


def t_dormant_with_vera(x: X):
    days = x.p.get("days_since_last_merchant_message")
    topic = _pretty(x.p.get("last_topic"))
    core = f"{x.sal}, it's been {days} days since we last spoke" if days else f"{x.sal}, it's been a while"
    core += f" (last topic: {topic})." if topic else "."
    core += f" Meanwhile your profile logged {_num(x.perf.get('views'))} views and {_num(x.perf.get('calls'))} calls in 30 days."
    th = _trend_hook(x)
    if th:
        core += " " + th
    ask = "Want a 3-line summary of what changed and the one thing worth fixing first? Reply YES."
    return core, ask, "binary_yes_no", "Re-engagement via reciprocity + verified numbers, tiny low-effort ask."


def t_winback_eligible(x: X):
    core = f"{x.sal}, it's been {x.p.get('days_since_expiry')} days since your plan lapsed"
    if x.p.get("perf_dip_pct"):
        core += f" and your visibility is down {_pct(x.p['perf_dip_pct'])}"
    if x.p.get("lapsed_customers_added_since_expiry"):
        core += f"; {x.p['lapsed_customers_added_since_expiry']} more customers have gone quiet since"
    core += "."
    ask = "Want me to reactivate it and send those customers a come-back offer? Reply YES."
    return core, ask, "binary_yes_no", "Win-back anchored on exact days/%/customer counts from payload; loss aversion."


def t_gbp_unverified(x: X):
    up = x.p.get("estimated_uplift_pct")
    core = f"{x.sal}, your Google profile is still unverified"
    core += f" — verified listings typically see ~{_pct(up)} more visibility." if up else "."
    if x.p.get("verification_path"):
        core += f" Quickest route: {_pretty(x.p['verification_path'])}."
    return core, "Want me to start the verification now (about 2 minutes)? Reply YES.", "binary_yes_no", "Single high-leverage profile fix with uplift figure from payload."


def t_supply_alert(x: X):
    it = _digest_item(x.cat, x.p.get("alert_id")) or {}
    core = f"{x.sal}, supply alert: {it.get('title', _pretty(x.p.get('molecule')) + ' recall')}"
    if it.get("source"):
        core += f" ({it['source']})"
    core += "."
    if x.p.get("affected_batches"):
        core += f" Affected batches: {', '.join(x.p['affected_batches'])}"
        core += f" ({x.p['manufacturer']})." if x.p.get("manufacturer") else "."
    ask = "Want me to draft a customer notice for patients on this molecule? Reply YES."
    return core, ask, "binary_yes_no", "Safety-critical alert with batch numbers; professional tone; ready customer notice offered."


def _vera_gist(x: X) -> str:
    """The factual part (no trailing question) of the last message Vera sent this merchant - it is the plan
    the merchant just said yes to, so reusing it is grounded, not invented."""
    for h in reversed(x.m.get("conversation_history") or []):
        if h.get("from") == "vera":
            sents = re.split(r"(?<=[.!?])\s+", (h.get("body") or "").strip())
            return " ".join(s for s in sents if not s.endswith("?")).strip()
    return ""


def t_active_planning_intent(x: X):
    topic = _pretty(x.p.get("intent_topic"))
    o, loc, gist = x.offer(), x.ident.get("locality"), _vera_gist(x)
    core = f"{x.sal}, locking in {topic}"
    core += f": {gist}" if gist else ":"
    if "thali" in topic or "corporate" in topic:
        core += f" Proposed: a pre-booked office lunch box{' for offices around ' + loc if loc else ''}"
        core += f", built on your “{o}”." if o else "."
    elif o and not gist:
        core += f" Proposed: a launch offer in the style of “{o}” with a Google post + WhatsApp announcement."
    ask = "Reply YES and I'll finalise the wording and prepare the post for your review."
    return core, ask, "binary_yes_no", "Merchant already said yes: no qualifying question. Draft restates the plan agreed in the conversation history plus their real offer/locality (all grounded)."


def t_generic_merchant(x: X):
    core = f"{x.sal}, quick update on {x.name}: {_num(x.perf.get('views'))} views, {_num(x.perf.get('calls'))} calls, {_num(x.perf.get('directions'))} directions in the last 30 days."
    o = x.offer()
    ask = f"Want me to draft a post around “{o}”? Reply YES." if o else "Want me to suggest your next best offer? Reply YES."
    return core, ask, "binary_yes_no", "Generic fallback using only verified 30d performance numbers."


# --------------------------------------------------------------------------- customer-facing templates
def _clang(c):
    p = ((c or {}).get("identity", {}).get("language_pref") or "en").lower()
    if p == "hi":
        return "hi"
    if "hi" in p and "mix" in p:
        return "mix"
    return "en"


def _L(lang, en, mix, hi):
    return {"en": en, "mix": mix, "hi": hi}[lang]


def _cust_ctx(x: X):
    c = x.c or {}
    name = (c.get("identity", {}) or {}).get("name", "there")
    rel = c.get("relationship", {}) or {}
    pref = _pretty((c.get("preferences", {}) or {}).get("preferred_slots"))
    return c, name, rel, pref, _clang(c)


def t_recall_due(x: X):
    c, n, rel, pref, lg = _cust_ctx(x)
    svc = _pretty(x.p.get("service_due")) or (_pretty((rel.get("services_received") or ["visit"])[-1]))
    slots = [_slot_label(s) for s in (x.p.get("available_slots") or [])][:3]
    o = x.active_offer()
    off = f" Current offer: {o}." if o else ""
    emoji = " 🦷" if x.slug == "dentists" else ""
    if slots:
        sl = "; ".join(f"{i + 1}) {s}" for i, s in enumerate(slots))
        body = _L(lg,
                  f"Hi {n}, {x.name} here{emoji}. Your {svc} is due.{off} Slots ready for you: {sl}. Reply {'/'.join(str(i + 1) for i in range(len(slots)))} to book, or tell us a time that works.",
                  f"Hi {n}, {x.name} here{emoji}. Aapka {svc} due hai.{off} Apke liye slots ready hain: {sl}. {'/'.join(str(i + 1) for i in range(len(slots)))} reply karein, ya apna time bata dein.",
                  f"Namaste {n} ji, {x.name} se{emoji}. Aapka {svc} due hai.{off} Slots: {sl}. {'/'.join(str(i + 1) for i in range(len(slots)))} reply karein ya apna time batayein.")
        return body, "", "multi_choice_slot", "Customer recall on merchant's behalf; real slots from payload; language + slot preference honoured."
    has_svc = bool(x.p.get("service_due") or rel.get("services_received"))
    lv = _date(rel.get("last_visit"))
    due_en = f"Your {svc} is due (last visit {lv})." if has_svc else f"It's been a while since your last visit on {lv}."
    due_hi = f"Aapka {svc} due hai (last visit {lv})." if has_svc else f"Aapki last visit ({lv}) ko kaafi time ho gaya."
    ask_en = f"Shall we pencil in a {pref} slot?" if pref else "Which day works for you?"
    ask_hi = f"{pref} ka slot rakh dein?" if pref else "Kaunsa din suit karega?"
    body = _L(lg,
              f"Hi {n}, {x.name} here{emoji}. {due_en}{off} {ask_en}",
              f"Hi {n}, {x.name} here{emoji}. {due_hi}{off} {ask_hi}",
              f"Namaste {n} ji, {x.name} se{emoji}. {due_hi}{off} {ask_hi}")
    return body, "", "open_ended", "Recall without inventing slots (none in payload); asks for preferred time."


def t_appointment_tomorrow(x: X):
    c, n, rel, pref, lg = _cust_ctx(x)
    body = _L(lg,
              f"Hi {n}, a reminder from {x.name}: your appointment is tomorrow. Reply YES to confirm or tell us a new time.",
              f"Hi {n}, {x.name} se reminder: aapka appointment kal hai. Confirm ke liye YES reply karein, ya naya time bata dein.",
              f"Namaste {n} ji, {x.name} se yaad dilana hai: aapka appointment kal hai. Confirm ke liye YES likhein ya naya samay batayein.")
    return body, "", "binary_yes_no", "Appointment reminder; no time/service invented because the payload has none."


def t_chronic_refill_due(x: X):
    if x.slug != "pharmacies" and not x.p.get("molecule_list"):
        return t_recall_due(x)
    c, n, rel, pref, lg = _cust_ctx(x)
    mol = ", ".join(x.p.get("molecule_list", []) or [])
    runs = _date(x.p.get("stock_runs_out_iso")) if x.p.get("stock_runs_out_iso") else None
    deliv = x.p.get("delivery_address_saved")
    if mol:
        en = f"Hi {n}, {x.name} here. Your {mol} refill is due" + (f" — current stock runs out around {runs}" if runs else "") + "."
        hi = f"Namaste {n} ji, {x.name} se. Aapki {mol} ki refill due hai" + (f" — stock {runs} tak chalega" if runs else "") + "."
    else:
        en = f"Hi {n}, {x.name} here. Your monthly medicine refill is due."
        hi = f"Namaste {n} ji, {x.name} se. Aapki monthly dawai ki refill due hai."
    tail_en = " Shall we send it to your saved address? Reply YES." if deliv else " Want us to keep it ready for pickup? Reply YES."
    tail_hi = " Saved address par bhej dein? YES reply karein." if deliv else " Pickup ke liye ready rakhein? YES reply karein."
    body = _L(lg, en + tail_en, hi + tail_hi, hi + tail_hi)
    return body, "", "binary_yes_no", "Chronic refill before stock-out; uses only molecules/dates from payload; delivery option only if address saved."


def t_trial_followup(x: X):
    c, n, rel, pref, lg = _cust_ctx(x)
    opts = [_slot_label(s) for s in (x.p.get("next_session_options") or [])][:2]
    td = _date(x.p.get("trial_date")) if x.p.get("trial_date") else "your trial"
    if opts:
        o = " or ".join(opts)
        body = _L(lg, f"Hi {n}, {x.name} here. Hope the trial on {td} went well! Next session: {o}. Reply YES to book it.",
                  f"Hi {n}, {x.name} se. {td} ka trial kaisa laga? Next session: {o}. Book karne ke liye YES reply karein.",
                  f"Namaste {n} ji, {x.name} se. {td} ka trial kaisa laga? Agla session: {o}. Book ke liye YES likhein.")
        return body, "", "binary_yes_no", "Trial follow-up with real next-session option from payload."
    body = _L(lg, f"Hi {n}, {x.name} here. How did the trial go? Which day works for your next session — {pref or 'any day'}?",
              f"Hi {n}, {x.name} se. Trial kaisa laga? Next session ke liye kaunsa din theek rahega?",
              f"Namaste {n} ji, {x.name} se. Trial kaisa laga? Agle session ke liye kaunsa din theek rahega?")
    return body, "", "open_ended", "Trial follow-up; no session options in payload so asks for a preferred day."


def t_customer_lapsed(x: X):
    c, n, rel, pref, lg = _cust_ctx(x)
    days = x.p.get("days_since_last_visit")
    focus = _pretty(x.p.get("previous_focus"))
    o = x.active_offer()
    off = f" Right now: {o}." if o else ""
    gap_en = f"It's been {days} days" if days else f"We haven't seen you since {_date(rel.get('last_visit'))}"
    gap_hi = f"{days} din ho gaye" if days else f"Aapko {_date(rel.get('last_visit'))} ke baad dekha nahi"
    foc_en = f" — we'd love to help you get back to your {focus} goal." if focus else " — we'd love to see you again."
    foc_hi = f" — aapke {focus} goal par wapas aane mein madad karenge." if focus else " — aapko dobara dekhna accha lagega."
    body = _L(lg, f"Hi {n}, {x.name} here. {gap_en}{foc_en}{off} Want us to hold a slot for you? Reply YES.",
              f"Hi {n}, {x.name} se. {gap_hi}{foc_hi}{off} Ek slot hold kar dein? YES reply karein.",
              f"Namaste {n} ji, {x.name} se. {gap_hi}{foc_hi}{off} Slot hold kar dein? YES likhein.")
    return body, "", "binary_yes_no", "Soft win-back using relationship facts only; one binary CTA; no pressure."


def t_wedding_followup(x: X):
    c, n, rel, pref, lg = _cust_ctx(x)
    prog = _pretty(x.p.get("next_step_window_open"))
    wd = _date(x.p.get("wedding_date"))
    body = _L(lg, f"Hi {n}, {x.name} here. With your big day on {wd}, the {prog} window is open now. Want us to hold a start date? Reply YES.",
              f"Hi {n}, {x.name} se. Aapki shaadi {wd} ko hai — {prog} ka window ab open hai. Start date hold kar dein? YES reply karein.",
              f"Namaste {n} ji, {x.name} se. Aapki shaadi {wd} ko hai — {prog} ka samay shuru ho gaya hai. Start date hold kar dein? YES likhein.")
    return body, "", "binary_yes_no", "Wedding follow-up after the trial; next-step window and date straight from payload."


_KIND = {
    "research_digest": t_research_digest, "regulation_change": t_regulation_change,
    "cde_opportunity": t_cde_opportunity, "perf_dip": t_perf_dip, "perf_spike": t_perf_spike,
    "seasonal_perf_dip": t_seasonal_perf_dip, "renewal_due": t_renewal_due,
    "festival_upcoming": t_festival_upcoming, "category_seasonal": t_category_seasonal,
    "ipl_match_today": t_ipl_match_today, "competitor_opened": t_competitor_opened,
    "milestone_reached": t_milestone_reached, "review_theme_emerged": t_review_theme_emerged,
    "curious_ask_due": t_curious_ask_due, "dormant_with_vera": t_dormant_with_vera,
    "winback_eligible": t_winback_eligible, "gbp_unverified": t_gbp_unverified,
    "supply_alert": t_supply_alert, "active_planning_intent": t_active_planning_intent,
}
_CUSTOMER_KIND = {
    "recall_due": t_recall_due, "appointment_tomorrow": t_appointment_tomorrow,
    "chronic_refill_due": t_chronic_refill_due, "trial_followup": t_trial_followup,
    "customer_lapsed_soft": t_customer_lapsed, "customer_lapsed_hard": t_customer_lapsed,
    "wedding_package_followup": t_wedding_followup,
}


# Hinglish ask-lines for non-dentist merchants whose languages include Hindi (keeps facts in the English core).
def _hi_perf_dip(x, ask):
    o, lp = x.offer(), x.lapsed()
    if not o:
        return ask
    tgt = f" aur {_num(lp)} lapsed customers ko WhatsApp" if lp else ""
    return f"Kya main “{o}” ko Google post{tgt} se aaj push kar doon? YES reply karein."


_HI_ASK = {
    "t_regulation_change": lambda x, a: "Kya main aapke SOP file ke liye ek page ka compliance checklist bana doon? YES reply karein.",
    "t_perf_dip": _hi_perf_dip,
    "t_perf_spike": lambda x, a: "Is momentum ko aage badhane ke liye ek follow-up post draft kar doon? YES reply karein.",
    "t_seasonal_perf_dip": lambda x, a: "Paid acquisition ke bajay existing members ke liye retention push draft kar doon? YES reply karein.",
    "t_renewal_due": lambda x, a: "Visibility mein gap na aaye, isliye renewal link bhej doon? YES reply karein.",
    "t_festival_upcoming": lambda x, a: f"Us offer ke saath {x.p.get('festival') or 'festive'} ka post + WhatsApp broadcast draft kar doon? YES reply karein.",
    "t_category_seasonal": lambda x, a: "Isse is hafte ki shelf-reorder list bana doon? YES reply karein.",
    "t_ipl_match_today": lambda x, a: "Kickoff se pehle match-night combo post + WhatsApp draft kar doon? YES reply karein.",
    "t_competitor_opened": lambda x, a: "Price ki race ke bajay us strength par post draft kar doon? YES reply karein.",
    "t_milestone_reached": lambda x, a: a if not (x.p.get("value_now") and x.p.get("milestone_value")) else "Recent customers ko review-request WhatsApp bhej doon taaki is hafte target cross ho? YES reply karein.",
    "t_review_theme_emerged": lambda x, a: ("Isse ek Google post bana doon taaki naye customers dekh sakein? YES reply karein." if getattr(x, "positive", False)
                                            else "Ek polite public reply + team ke liye fix note draft kar doon? YES reply karein."),
    "t_curious_ask_due": lambda x, a: "Ek line mein reply kar dijiye, main usse Google post + offer idea bana dungi.",
    "t_dormant_with_vera": lambda x, a: "3 line ka summary chahiye — kya badla aur sabse pehle kya fix karein? YES reply karein.",
    "t_winback_eligible": lambda x, a: "Plan reactivate karke un customers ko come-back offer bhej doon? YES reply karein.",
    "t_gbp_unverified": lambda x, a: "Verification abhi shuru kar doon (lagbhag 2 minute)? YES reply karein.",
    "t_supply_alert": lambda x, a: "Is molecule wale customers ke liye notice draft kar doon? YES reply karein.",
    "t_active_planning_intent": lambda x, a: "YES reply karein, main wording final karke post review ke liye bhej dungi.",
}


def compose_template(category, merchant, trigger, customer=None) -> dict:
    x = X(category, merchant, trigger, customer)
    cust_fn = _CUSTOMER_KIND.get(x.kind)
    if cust_fn and customer:
        try:
            body, cta_hint, cta, why = cust_fn(x)
        except Exception:
            body = f"Hi {(customer.get('identity') or {}).get('name', 'there')}, {x.name} here. Is now a good time to book your next visit? Reply YES."
            cta, why = "binary_yes_no", "Safe fallback customer message."
        parts = [x.name, body]
        send_as = "merchant_on_behalf"
        text = body
    else:
        fn = _KIND.get(x.kind, t_generic_merchant)
        try:
            core, ask, cta, why = fn(x)
        except Exception:
            fn = t_generic_merchant
            core, ask, cta, why = fn(x)
        if x.mix and fn.__name__ in _HI_ASK:
            ask = _HI_ASK[fn.__name__](x, ask)
        text = f"{core} {ask}".strip()
        parts = [x.sal, core, ask]
        send_as = "vera"
    skey = trigger.get("suppression_key") or f"{x.kind}:{merchant.get('merchant_id')}:{trigger.get('id')}"
    return {
        "body": text, "cta": cta, "send_as": send_as, "suppression_key": skey, "rationale": why,
        "template_name": f"{'merchant' if send_as != 'vera' else 'vera'}_{x.kind or 'generic'}_v1",
        "template_params": parts,
    }


# --------------------------------------------------------------------------- LLM layer
_SYSTEM = """You write WhatsApp messages for magicpin's merchant assistant "Vera".
You receive four contexts (category, merchant, trigger, optional customer) plus a REFERENCE DRAFT that is already
factually safe. Produce a better final message.

HARD RULES
- Use ONLY facts present in the contexts. Never invent numbers, names, offers, dates, research or competitors.
- Do NOT add quantities, minimums, durations, ages, batch sizes or prices that are not in the contexts or conversation_history (no made-up "5+ covers" or "4-week" unless it is in the data).
- Anchor on 1-2 verifiable specifics (number, date, headline, source, peer stat) and say clearly WHY NOW (the trigger).
- Peer/colleague tone, category-correct vocabulary; obey category voice.taboo words (never use them).
- Service+price phrasing ("Haircut @ ₹99") over "X% off". Use the merchant's real offers only.
- Match language: Hindi-English mix (Roman script) if merchant languages include hi and category is not dentists; dentists: clinical English with light Hindi allowed. Customer messages follow customer.identity.language_pref.
- In Hindi-English, keep grammar natural: ask the question first, then a separate final sentence "Reply YES." (e.g. "Review ke liye bhej doon? Reply YES.").
- No greetings fluff ("I hope you are well"), no re-introducing yourself, no hype/ALL CAPS.
- ONE primary CTA, placed in the LAST sentence. Binary (Reply YES) for action triggers; none/open question for pure information or curious asks. Slot-choice (1/2) allowed only for customer booking.
- Merchant-facing: send_as "vera". Customer-facing: written as the merchant (send_as "merchant_on_behalf").
- Keep it short (about 35-75 words). Use compulsion levers: curiosity, loss aversion, social proof only if in data, effort externalization ("I've drafted - just say go"), reciprocity.
Return ONLY JSON: {"body": str, "cta": one of [open_ended, binary_yes_no, binary_confirm_cancel, multi_choice_slot, none], "rationale": str}"""


def _trim(cat, m, t, c) -> dict:
    cat2 = {k: cat.get(k) for k in ("slug", "voice", "peer_stats", "offer_catalog", "seasonal_beats", "trend_signals")}
    tid = (t.get("payload") or {})
    ids = {tid.get("top_item_id"), tid.get("digest_item_id"), tid.get("alert_id")}
    cat2["digest"] = [d for d in cat.get("digest", []) if d.get("id") in ids] or (cat.get("digest", [])[:3])
    m2 = {k: m.get(k) for k in ("merchant_id", "identity", "subscription", "performance", "offers", "customer_aggregate", "signals", "review_themes")}
    m2["conversation_history"] = (m.get("conversation_history") or [])[-4:]
    return {"category": cat2, "merchant": m2, "trigger": t, "customer": c}


def _numbers(s: str):
    return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,]*\.?\d*", s)}


_QTY = (r"(covers?|boxes|box|plates?|orders?|classes|class|sessions?|days?|weeks?|months?|members?|people|persons?|"
        r"seats?|slots?|patients?|customers?|batch(?:es)?|kids?|years?|minutes?|hours?)")


def qty_ok(body: str, blob: str) -> bool:
    """A quantity phrase like '5+ covers' / '4-week' / '3 classes' must literally exist in the contexts.
    (Plain number grounding is too weak for small numbers, which appear somewhere in any big JSON.)"""
    b = blob.lower().replace(",", "")
    text = body.lower().replace(",", "")
    for m in re.finditer(r"(\d+\+?)[\s-]*" + _QTY + r"\b", text):
        num, noun = m.group(1), m.group(2)
        if not re.search(re.escape(num) + r"[\s-]*" + re.escape(noun[:4]), b):
            return False
    for m in re.finditer(r"\d+\+", text):            # any bare "N+" claim
        if m.group(0) not in b:
            return False
    return True


def _validate(res: dict, blob: str, cat: dict, customer) -> bool:
    body = (res.get("body") or "").strip()
    if not body or len(body) > 900 or res.get("cta") not in CTAS:
        return False
    low = body.lower()
    taboos = [re.sub(r"\(.*?\)", "", w).strip().lower() for w in (cat.get("voice", {}) or {}).get("vocab_taboo", [])]
    if any(w and w in low for w in taboos):
        return False
    if re.search(r"hope you('| a)re (doing )?well|i('m| am) reaching out", low):
        return False
    known = grounded_numbers(blob)
    chk = re.sub(r"\b\d\)", " ", body)                                        # "1)" slot markers
    chk = re.sub(r"[Rr]eply \d(?:\s*[/,]\s*\d)*(?:\s*(?:or|ya)\s*\d)?", " ", chk)   # "Reply 1 or 2"
    for n in _numbers(chk):                       # no small-number loophole: "5+ covers" must exist in the data
        if n and n not in known:
            return False
    if not qty_ok(body, blob):
        return False
    if res.get("cta") == "multi_choice_slot" and not customer:
        return False
    return True


def compose(category: dict, merchant: dict, trigger: dict, customer: dict | None = None) -> dict:
    key = hashlib.sha1(json.dumps([category.get("slug"), merchant, trigger, customer, llm.available()],
                                  sort_keys=True, default=str).encode()).hexdigest()
    if key in _CACHE:
        return dict(_CACHE[key])
    base = compose_template(category, merchant, trigger, customer)
    out = base
    if llm.available():
        try:
            ctx = _trim(category, merchant, trigger, customer)
            user = ("CONTEXTS:\n" + json.dumps(ctx, ensure_ascii=False) +
                    "\n\nREFERENCE DRAFT:\n" + base["body"] +
                    f"\n\nsend_as={base['send_as']}. Return the JSON now.")
            res = llm.extract_json(llm.complete(_SYSTEM, user, max_tokens=700, timeout=18))
            blob = json.dumps(ctx, ensure_ascii=False).replace(",", "")
            if _validate(res, blob, category, customer):
                out = dict(base)
                out.update(body=res["body"].strip(), cta=res["cta"],
                           rationale=(res.get("rationale") or base["rationale"]).strip())
                out["template_params"] = [base["template_params"][0], out["body"]]
        except Exception:
            out = base
    _CACHE[key] = dict(out)
    return out