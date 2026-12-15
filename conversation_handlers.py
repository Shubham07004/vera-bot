"""Optional deliverable from the brief (§7.4): respond(state, merchant_message) -> dict.

`state` is a plain dict like {"conversation_id": ..., "merchant": {...}, "category": {...}, "trigger": {...},
"history": [...], "turn_number": 2}. The HTTP server in bot.py keeps its own richer state; this is a thin wrapper
so the multi-turn logic can be demonstrated/tested without running the server.
"""
import conversation as cv


def respond(state: dict, merchant_message: str) -> dict:
    trig = state.get("trigger") or {}
    conv = state.setdefault("_conv", cv.new_conv(state.get("conversation_id", "conv_local"),
                                                  (state.get("merchant") or {}).get("merchant_id"),
                                                  None, trig.get("id"), trig.get("kind", "")))
    ctx = {"merchant": state.get("merchant") or {}, "category": state.get("category") or {}, "trigger": trig or None, "customer": state.get("customer")}
    return cv.respond(conv, merchant_message, state.get("from_role", "merchant"), int(state.get("turn_number", 0) or 0), ctx)
