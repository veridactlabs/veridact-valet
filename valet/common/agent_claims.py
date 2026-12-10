"""
What a request says about the agent behind it, recorded on receipts and never used to decide.

Two receipt fields come from here (Valet profile, "Receipt format"):

  act_chain       The RFC 8693 actor chain from the access token, current actor first, then each prior actor
                  (nested `act`). The token's issuer asserted it; the bank checks only that the current actor is
                  the client the token was issued to. A sub-agent chain longer than MAX_HOPS is cut, and the
                  receipt says so (`act_chain_truncated`).
  agent_asserted  What the agent says about itself, labelled as the agent's words: today, the model it runs on.
                  Sent as the `Valet-Agent-Model` header on the API, or as `_meta["net.veridact/agent-model"]` on an
                  MCP tools/call. Anything that doesn't look like a model identifier is dropped, not refused.

Neither field changes a decision. They answer an auditor's questions (which agent, acting for which other agent,
on which model?) without trusting the agent for anything.
"""
from __future__ import annotations

import contextvars
import re
from typing import Any

MODEL_HEADER = "Valet-Agent-Model"
MODEL_META = "net.veridact/agent-model"
MAX_HOPS = 10
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,99}")

# Filled by the API once it has verified the access token; receipts read it (valet/bank/receipts.py).
current_agent: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("valet_agent", default=None)


def act_chain(act: Any) -> tuple[list[dict[str, str]], bool]:
    """The actor chain, current actor first, and whether it was cut at MAX_HOPS."""
    chain: list[dict[str, str]] = []
    while isinstance(act, dict) and isinstance(act.get("sub"), str) and act["sub"]:
        if len(chain) == MAX_HOPS:
            return chain, True
        hop = {"sub": act["sub"][:255]}
        if isinstance(act.get("iss"), str) and act["iss"]:
            hop["iss"] = act["iss"][:255]
        chain.append(hop)
        act = act.get("act")
    return chain, False


def reported_model(value: Any) -> str | None:
    """The agent's own model identifier, if it sent one that looks like one."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _MODEL.fullmatch(value) else None


def receipt_fields(act: Any = None, model: Any = None) -> dict[str, Any]:
    """The receipt fields for one request. Empty when the request said nothing."""
    out: dict[str, Any] = {}
    chain, cut = act_chain(act)
    if chain:
        out["act_chain"] = chain
        if cut:
            out["act_chain_truncated"] = True
    if m := reported_model(model):
        out["agent_asserted"] = {"model": m}
    return out
