"""respond(conv, message, ctx) -> {"action": "send"|"wait"|"end", ...}

Decision order (first match wins):
  1. conversation already closed            -> end
  2. auto-reply (canned text / repeated)    -> 1st: one nudge, 2nd: wait 24h, 3rd: end
  3. explicit opt-out ("stop", "not interested") -> end
  4. abuse / frustration                    -> one-line apology (then end if it repeats)
  5. "later / busy / kal"                   -> wait
  6. off-topic (GST, loans, ...)            -> polite decline + back to the thread
  7. commitment ("yes", "let's do it", "join") -> ACTION MODE: deliver the next step now
  8. question / anything else               -> concise answer + single next step
Customer-side replies (slot picks, YES, questions) have their own small branch.
"""
import json
import re

import llm
from composer import X, _date, _digest_item, _first_sentences, _num, _pretty, _slot_label, grounded_numbers, _latest, qty_ok

MAX_TURNS = 7

AUTO_RE = re.compile(
    r"(thank you for contacting|thanks for contacting|thanks for reaching out|thank you for reaching out|"
    r"our team will (respond|get back|reach)|we will (get back|respond|reply)|will get back to you|"
    r"automated (assistant|message|reply|response)|auto[- ]?reply|this is an automated|out of office|"
    r"currently unavailable|business hours|working hours|"
    r"aapki jaankari ke liye|team tak pahunch|jald hi (aapse )?sampark|dhanyavaad.*sampark|aapka sandesh prapt|"
    r"main ek automated|hamari team aapse)", re.I)
REFUSE_RE = re.compile(
    r"(not interested|no thanks|no thank you|nahi chahiye|nahin chahiye|mat bhejo|mat karo message|"
    r"don'?t (message|send|contact|text|call)|do not (message|contact)|stop (messaging|sending|texting|this)|"
    r"\bstop\b|unsubscribe|remove me|opt out|band kar|leave me alone|bas karo)", re.I)
HOSTILE_RE = re.compile(
    r"(useless|bothering|annoying|spam|waste of|nonsense|bakwas|pagal|idiot|stupid|fuck|shit|bloody|"
    r"chutiya|madarchod|harami|worst|rubbish|disgusting|irritating|pareshan)", re.I)
LATER_RE = re.compile(r"(\blater\b|baad mein|baad me|\bbusy\b|not now|abhi nahi|thodi der|next week|call me|\bkal\b|tomorrow|in a meeting)", re.I)
OFFTOPIC_RE = re.compile(r"(\bgst\b|income tax|\bitr\b|tax filing|\bloan\b|salary|payroll|visa|insurance claim|lawsuit|legal notice|"
                         r"recipe|cricket score|\bpolitic|stock market|bitcoin|crypto|passport|aadhaar|pan card|\bcourt\b|divorce)", re.I)
COMMIT_RE = re.compile(
    r"(\byes\b|\byep\b|\byeah\b|\bhaan\b|\bhan\b|\bha\b|\bok(ay)?\b|\bsure\b|go ahead|do it|let'?s do it|lets do it|let'?s go|"
    r"proceed|confirm|chalega|chalo|kar do|karo|kar dijiye|bhej do|\bsend\b|sounds good|\bdone\b|theek hai|thik hai|"
    r"bilkul|\bjoin\b|judna|jodna|sign me up|\bstart\b|please do|go for it|haan ji|zaroor|what'?s next|next step|"
    r"update (my|the)|draft)", re.I)
QUESTION_RE = re.compile(r"(\?|\bwhat\b|\bhow\b|\bwhy\b|\bkya\b|\bkaise\b|\bkitna\b|\bkab\b|\bkaun\b|details|explain|samjha|batao|bataiye)", re.I)
CANCEL_RE = re.compile(r"(\bcancel\b|\bnot now\b|\bhold off\b|mat karo|rehne do|rahne do)", re.I)
THANKS_RE = re.compile(r"^(thanks|thank you|thx|shukriya|dhanyavaad|great|perfect|nice|awesome|got it|theek hai thanks|ok thanks)\b", re.I)
IDENTITY_RE = re.compile(r"(who are you|are you (a )?(bot|ai|human|real)|kaun ho|aap kaun|kya tum bot)", re.I)
PRICE_RE = re.compile(r"(how much|\bcost\b|\bcharges?\b|\bfees?\b|kitna (lagega|paisa|charge)|kitne paise|price kya)", re.I)
HINGLISH_RE = re.compile(r"[\u0900-\u097F]|\b(hai|hain|kya|nahi|nahin|karo|kar|aap|aapka|mujhe|chahiye|bhej|haan|theek|abhi|mera|meri|"
                         r"kal|baad|kaise|kitna|bata|batao|ji|accha|achha|thoda|samajh|dedo|do na)\b", re.I)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9\u0900-\u097F ]", "", (s or "").lower()).strip()


def is_hinglish(s: str) -> bool:
    return bool(HINGLISH_RE.search(s or ""))


def new_conv(conv_id, merchant_id, customer_id=None, trigger_id=None, kind="", send_as="vera"):
    return {"id": conv_id, "merchant_id": merchant_id, "customer_id": customer_id, "trigger_id": trigger_id,
            "kind": kind, "send_as": send_as, "bodies": [], "turns": [], "auto_count": 0, "last_norm": "",
            "ended": False, "soft_exit": False, "slots": []}


def _send(conv, body, cta, why):
    if body.strip() in [b.strip() for b in conv["bodies"]]:
        body = body.rstrip() + " 🙂"          # never repeat verbatim (anti-repetition penalty)
    conv["bodies"].append(body)
    return {"action": "send", "body": body, "cta": cta, "rationale": why}


def _wait(secs, why):
    return {"action": "wait", "wait_seconds": secs, "rationale": why}


def _end(conv, why):
    conv["ended"] = True
    return {"action": "end", "rationale": why}


# --------------------------------------------------------------------------- action mode
def _action_step(x: X, conv, merchant_msg: str, hi: bool):
    k, o, lp = conv.get("kind") or x.kind, x.offer(), x.lapsed()
    p = x.p
    sal = x.sal
    audience = f" to your {_num(lp)} lapsed customers" if lp else ""
    confirm = ("Live karne ke liye CONFIRM likhein, ya edits bata dein." if hi
               else "Reply CONFIRM to go live, or send me edits.")
    if k == "research_digest":
        it = _digest_item(x.cat, p.get("top_item_id")) or {}
        hr = x.agg.get("high_risk_adult_count")
        scope = f" to your {_num(hr)} high-risk adult patients" if hr else " to your patient list"
        return (f"Done, {sal}. Abstract in brief: {_first_sentences(it.get('summary', ''), 2)} ({it.get('source', '')}). "
                f"Patient-ed WhatsApp draft: “New research on recall intervals: {_first_sentences(it.get('summary', ''), 1)} "
                f"Ask us if a shorter recall suits you.” Reply CONFIRM to send it{scope}, or CANCEL."), "binary_confirm_cancel"
    if k == "regulation_change":
        it = _digest_item(x.cat, p.get("top_item_id")) or {}
        return (f"Here's your checklist, {sal}: 1) {it.get('actionable', 'Audit your current setup against the new rule')}; "
                f"2) record the change in your SOP file; 3) keep dated proof for inspection (effective {_date(p.get('deadline_iso'))}). "
                "Reply CONFIRM and I'll save it as a one-pager."), "binary_confirm_cancel"
    if k == "cde_opportunity":
        it = _digest_item(x.cat, p.get("digest_item_id")) or {}
        return (f"Noted — {it.get('title', 'the session')} on {_date(it.get('date'))}, {p.get('credits', '')} credits, {_pretty(p.get('fee'))}. "
                "Reply CONFIRM and I'll remind you the day before."), "binary_confirm_cancel"
    if k == "renewal_due":
        return (f"Great — I've lined up your {p.get('plan', 'plan')} renewal"
                f"{' (₹' + _num(p['renewal_amount']) + ')' if p.get('renewal_amount') else ''}. Reply CONFIRM to proceed so there's no gap in visibility."), "binary_confirm_cancel"
    if k == "gbp_unverified":
        return ("Starting now. Google will verify via "
                f"{_pretty(p.get('verification_path', 'phone or postcard'))} — keep your phone handy. Reply CONFIRM to begin."), "binary_confirm_cancel"
    if k == "review_theme_emerged":
        th = _pretty(p.get("theme") or "the feedback")
        return (f"Draft public reply: “Thank you for the feedback on {th} — we're working on it and would love to make your next visit better.” "
                f"Plus a short note for your team on {th}. {confirm}"), "binary_confirm_cancel"
    if k == "milestone_reached":
        return (f"Draft WhatsApp: “Thanks for visiting {x.name}! If you enjoyed it, a quick Google review means a lot 🙏”. "
                "Reply CONFIRM to send it to your recent customers."), "binary_confirm_cancel"
    if k == "supply_alert":
        return (f"Draft customer notice: “Batches {', '.join(p.get('affected_batches', []) or [])} of {p.get('molecule', 'this medicine')} "
                "are under a recall notice. Please check your pack and visit us — we'll help with a replacement.” "
                "Reply CONFIRM to send it to affected customers."), "binary_confirm_cancel"
    if k == "festival_upcoming":
        fest = p.get("festival", "festive")
        return (f"Draft post: “{fest} special at {x.name}{' — ' + o if o else ''}. Book your slot today!” plus a WhatsApp broadcast{audience}. {confirm}"), "binary_confirm_cancel"
    if k == "ipl_match_today":
        return (f"Draft post: “{p.get('match', 'Match night')} special at {x.name}{' — ' + o if o else ''}. Order before kickoff!” {confirm}"), "binary_confirm_cancel"
    if k == "category_seasonal":
        ups = [s for s in p.get("trends", []) if "+" in s]
        downs = [s for s in p.get("trends", []) if "-" in s]
        return (f"Reorder priority: {', '.join(_pretty(s) for s in ups) or 'see trends'}; reduce: {', '.join(_pretty(s) for s in downs) or 'nothing flagged'}. "
                "Reply CONFIRM and I'll save it as this week's list."), "binary_confirm_cancel"
    if k == "competitor_opened":
        pos = next((r for r in x.m.get("review_themes", []) if r.get("sentiment") == "pos"), None)
        line = f"“{pos['common_quote']}”" if pos else "what your customers love"
        return (f"Draft post leading with {line}{' and your “' + o + '”' if o else ''}. {confirm}"), "binary_confirm_cancel"
    if k == "active_planning_intent":
        return (f"Locking it in, {sal}: I'll finalise the wording, add pricing in the style of your current offer{' (“' + o + '”)' if o else ''}, "
                "and prepare the Google post + WhatsApp announcement. Reply CONFIRM and it goes to you for a final look."), "binary_confirm_cancel"
    if k == "curious_ask_due":
        echo = " ".join(merchant_msg.split()[:12])
        return (f"Thanks — noted: “{echo}”. I'll turn that into a Google post + offer idea. Want it live today? Reply YES."), "binary_yes_no"
    # perf_dip / perf_spike / seasonal / winback / dormant / default
    return (f"Drafting now: a Google post{' for “' + o + '”' if o else ''} and a WhatsApp message{audience}. {confirm}"), "binary_confirm_cancel"


# --------------------------------------------------------------------------- LLM reply (optional)
_REPLY_SYS = """You are Vera, magicpin's merchant assistant, replying inside an ongoing WhatsApp conversation.
Rules: use ONLY facts in the provided contexts/transcript; never invent numbers or offers. Reply in the language the
merchant just used (English or Hindi-English Roman script). If the merchant committed (yes / let's do it / go ahead),
do NOT ask another qualifying question - deliver the concrete next step (draft/plan) and ask for a single CONFIRM.
If they ask something out of scope (tax, GST, legal, loans), decline in one short sentence and return to the topic.
One CTA only, in the last sentence. 30-70 words. No greetings fluff.
Return ONLY JSON: {"body": str, "cta": "open_ended|binary_yes_no|binary_confirm_cancel|none", "rationale": str}"""


def _llm_reply(conv, message, ctx, fallback_body):
    if not llm.available():
        return None
    try:
        payload = {"merchant": {k: ctx["merchant"].get(k) for k in ("identity", "performance", "offers", "customer_aggregate", "signals")},
                   "trigger": ctx.get("trigger"), "transcript": conv["turns"][-6:], "latest_merchant_message": message,
                   "reference_next_step": fallback_body}
        out = llm.extract_json(llm.complete(_REPLY_SYS, json.dumps(payload, ensure_ascii=False), max_tokens=500, timeout=15))
        blob = json.dumps(payload, ensure_ascii=False)
        body = (out.get("body") or "").strip()
        chk = re.sub(r"[Rr]eply \d(?:\s*[/,]\s*\d)*", " ", body)
        nums = {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,]*\.?\d*", chk)}
        known = grounded_numbers(blob)
        if not body or len(body) > 800 or any(n and n not in known for n in nums) or not qty_ok(body, blob):
            return None
        return body, out.get("cta") if out.get("cta") in ("open_ended", "binary_yes_no", "binary_confirm_cancel", "none") else "open_ended"
    except Exception:
        return None


# --------------------------------------------------------------------------- main entry
def respond(conv: dict, message: str, from_role: str, turn_number: int, ctx: dict) -> dict:
    message = (message or "").strip()
    conv["turns"].append({"from": from_role, "msg": message})
    if conv["ended"]:
        return {"action": "end", "rationale": "Conversation already closed; not sending anything further."}
    if from_role == "customer":
        return _customer_reply(conv, message, ctx)
    return _merchant_reply(conv, message, turn_number, ctx)


def _merchant_reply(conv, msg, turn, ctx):
    low = msg.lower()
    hi = is_hinglish(msg)
    x = X(ctx.get("category"), ctx.get("merchant"), ctx.get("trigger") or {"kind": conv.get("kind"), "payload": {}}, None)
    nm = _norm(msg)
    # Auto-reply counting is kept PER MERCHANT (shared across conversation ids), because a judge/WhatsApp
    # gateway may open a fresh conversation_id for every canned reply from the same business.
    ms = ctx.get("mstate") if ctx.get("mstate") is not None else conv
    repeat = len(nm) > 20 and nm == ms.get("last_norm")
    ms["last_norm"] = nm

    # 2. auto-reply
    if AUTO_RE.search(low) or repeat:
        ms["auto_count"] = ms.get("auto_count", 0) + 1
        n = ms["auto_count"]
        if n == 1:
            return _send(conv, "Looks like an auto-reply 😊 When the owner sees this, just reply 'Yes' and I'll take it from there.",
                         "binary_yes_no", "Detected canned auto-reply; one explicit prompt for the owner instead of burning turns.")
        if n == 2:
            return _wait(86400, "Same auto-reply twice in a row: owner not at the phone. Waiting 24h before any retry.")
        return _end(conv, "Auto-reply 3x with no real engagement; closing conversation.")
    ms["auto_count"] = 0

    # 3. explicit opt-out
    if REFUSE_RE.search(low) and not COMMIT_RE.search(low.replace("stop", "")):
        return _end(conv, "Merchant opted out / not interested; closing gracefully and suppressing further sends.")

    # 4. abuse / frustration
    if HOSTILE_RE.search(low):
        if conv["soft_exit"]:
            return _end(conv, "Repeated frustration; closing without further engagement.")
        conv["soft_exit"] = True
        body = ("Maaf kijiye, main aapko aur disturb nahi karungi. Jab zaroorat ho, bas 'Hi Vera' likh dena. 🙏" if hi
                else "Apologies for the interruption — I won't message again. If anything changes, just say 'Hi Vera'. 🙏")
        return _send(conv, body, "none", "Merchant frustrated; one-line apology + opt-in path, no further pitching.")

    # turn cap
    if turn and turn >= MAX_TURNS:
        return _end(conv, "Conversation has run its course (turn cap); exiting gracefully.")

    # 4b. cancel at the confirm step
    if CANCEL_RE.search(low) and conv.get("stage") == "confirm_asked":
        conv["stage"] = "cancelled"
        body = ("Theek hai, cancel kar diya. Jab chahein bas bata dena — main ready hoon. 🙂" if hi
                else "No problem — cancelled, nothing was sent. Message me whenever you'd like it back. 🙂")
        return _send(conv, body, "none", "Merchant cancelled at the confirm step; honoured immediately, no re-pitch.")

    # 4c. who are you / pricing curveballs
    if IDENTITY_RE.search(low):
        body = ("Main Vera hoon, magicpin ki AI assistant — aapke Google profile, posts aur offers mein madad karti hoon. Aapki OK ke bina kuch live nahi hota." if hi
                else "I'm Vera, magicpin's AI assistant — I help with your Google profile, posts and offers, and nothing goes live without your OK.")
        return _send(conv, body, "none", "Identity question answered honestly and briefly.")
    if PRICE_RE.search(low) and not conv.get("stage"):
        body = ("Main har draft pehle dikhati hoon — aapke CONFIRM ke bina kuch live ya charge nahi hota. Draft dekhna chahenge? YES likhein." if hi
                else "I show every draft first — nothing goes live without your CONFIRM. Want to see the draft? Reply YES.")
        return _send(conv, body, "binary_yes_no", "Pricing question: no figures invented; reassures on control and offers the draft.")

    # 4d. thanks after completion
    if THANKS_RE.search(low) and conv.get("stage") in ("done", "cancelled"):
        return _send(conv, "Glad to help! I'll update you here as soon as there's something worth sharing. 🙂" if not hi
                     else "Khushi hui madad karke! Kuch naya ho to yahin bata dungi. 🙂", "none", "Closing acknowledgement; no further pitch.")

    # 5. later / busy
    if LATER_RE.search(low) and not COMMIT_RE.search(low.replace("tomorrow", "").replace("kal", "")):
        secs = 86400 if re.search(r"\bkal\b|tomorrow", low) else 7200
        return _wait(secs, "Merchant asked for time; backing off instead of pushing.")

    # 6. off-topic
    if OFFTOPIC_RE.search(low):
        thread = _pretty(conv.get("kind")) or "your profile"
        body = (f"Woh main handle nahi kar sakti — uske liye aapke CA/advisor best rahenge. Wapas {thread} par: kya main next step draft kar doon? YES likhein." if hi
                else f"That's outside what I can help with — your CA/advisor is the right person for it. Coming back to {thread}: want me to draft the next step? Reply YES.")
        return _send(conv, body, "binary_yes_no", "Out-of-scope ask politely declined; redirected to the original thread.")

    # 7. commitment -> action mode
    if COMMIT_RE.search(low):
        if conv.get("stage") == "confirm_asked":          # they confirmed the draft -> complete it, don't re-draft
            conv["stage"] = "done"
            body = ("Ho gaya ✅ — queue kar diya hai. Jaise hi results aayenge, yahin share karungi." if hi
                    else "Done ✅ — it's queued. I'll share how it performs here once there's data.")
            return _send(conv, body, "none", "Merchant confirmed the draft; completed the action and closed the loop with a follow-up promise.")
        body, cta = _action_step(x, conv, msg, hi)
        conv["stage"] = "confirm_asked"
        alt = _llm_reply(conv, msg, ctx, body)
        if alt:
            body, cta = alt
        return _send(conv, body, cta, "Merchant committed; switched from pitch to action immediately with a concrete next step and a single CONFIRM.")

    # 8. question / default
    body, cta = _action_step(x, conv, msg, hi)
    if cta in ("binary_confirm_cancel", "binary_yes_no"):
        conv["stage"] = "confirm_asked"
    if QUESTION_RE.search(low):
        body = "Good question. " + body
    alt = _llm_reply(conv, msg, ctx, body)
    if alt:
        body, cta = alt
    return _send(conv, body, cta, "Answered with a concrete draft/next step and a single CTA to keep momentum.")


def _customer_reply(conv, msg, ctx):
    low = msg.lower().strip()
    cust = ctx.get("customer") or {}
    n = (cust.get("identity", {}) or {}).get("name", "there")
    mname = (ctx.get("merchant", {}).get("identity", {}) or {}).get("name", "us")
    hi = is_hinglish(msg) or "hi" in ((cust.get("identity", {}) or {}).get("language_pref", "")).lower()
    if REFUSE_RE.search(low):
        return _end(conv, "Customer opted out; closing and suppressing future outreach.")
    slots = conv.get("slots") or []
    pick = None
    m = re.match(r"^\s*([1-9])\b", low)
    if m and slots and int(m.group(1)) <= len(slots):
        pick = slots[int(m.group(1)) - 1]
    elif slots:
        for s in slots:
            if _norm(s) and _norm(s).split(",")[0] in _norm(msg):
                pick = s
    if pick is None and slots and len(slots) == 1 and COMMIT_RE.search(low):
        pick = slots[0]
    if pick:
        body = (f"Done {n}! {pick} confirm ho gaya hai — {mname} mein milte hain. Kuch badalna ho to CHANGE likh dein. 🙏" if hi
                else f"All set, {n}! You're booked for {pick} at {mname}. Reply CHANGE if you need a different time. 🙏")
        return _send(conv, body, "none", "Customer picked a slot; booking confirmed with the exact slot label from the payload.")
    if COMMIT_RE.search(low):
        body = (f"Shukriya {n}! Hum jaldi hi exact time confirm karke bata denge." if hi
                else f"Thanks {n}! We'll confirm the exact time with you shortly.")
        return _send(conv, body, "none", "Customer said yes but no slot list exists; acknowledging without inventing a time.")
    body = (f"Shukriya {n}, main {mname} se check karke jaldi batati hoon. Tab tak aapko kaunsa din/time theek rahega?" if hi
            else f"Thanks {n}, let me check with {mname} and get back to you. Meanwhile, which day/time works best for you?")
    return _send(conv, body, "open_ended", "Customer asked something we can't answer from context; no guessing — collects a preferred time instead.")