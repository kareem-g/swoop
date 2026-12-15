"""Fast decision checks: typed yes/no/pick questions.

Used for: is this speech addressed to Swoop? is the request complete?
is the task done? does this look risky? is the frame stale?
Answers come from any provider via structured output, with an offline
heuristic fallback so the checks still work with no key / no network.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

QUESTIONS = {
    "for_me": "Is this speech addressed to the assistant (a request or "
              "command), rather than conversation with someone else?",
    "complete": "Does this request sound complete and actionable as-is, "
                "rather than cut off mid-thought?",
    "done": "Given the request and the latest screen description, is the "
            "task finished? A task that is blocked on something only "
            "the user can do (sign-in, identity verification, captcha, "
            "password, payment confirmation) also counts as finished "
            "for the agent: answer true so it stops and hands over.",
    "risky": "Would the next action be hard to undo (send, delete, buy, "
             "pay, submit, publish)?",
    "stale": "Does the screen look unchanged/stale compared with before, "
             "suggesting the last action had no effect?",
}


@dataclass
class Decision:
    answer: bool | str
    source: str            # "provider" | "heuristic"
    detail: str = ""


# ---------------------------------------------------------------- heuristics
_COMMAND_VERBS = re.compile(
    r"\b(open|close|click|type|write|send|find|search|play|pause|scroll|"
    r"show|tell|remind|book|order|download|install|delete|move|copy|"
    r"paste|save|print|turn|set|check|read|summarize|translate)\b",
    re.IGNORECASE)
_TRAILING_CUT = re.compile(
    r"\b(and|the|a|an|to|for|with|in|on|of|then|um+|uh+|er+)\s*$",
    re.IGNORECASE)
_RISKY = re.compile(
    r"\b(send|delete|buy|purchase|pay|checkout|submit|publish|erase|"
    r"transfer|withdraw|discard)\b", re.IGNORECASE)
BLOCKED_WORDS = re.compile(
    r"\b(verify your identity|identity verification|captcha|"
    r"two[- ]factor|2fa|sms code|phone prompt|needs you|"
    r"user action|payment confirmation|blocked|"
    r"password (is )?(required|needed|prompt))\b",
    re.IGNORECASE)
# Mere "Sign in / Sign up buttons are showing" is a loaded page, not
# a wall. Sign-in counts as blocked only with wall context.
_SIGNIN_WALL = re.compile(
    r"\b(sign[- ]?in|log[- ]?in)\b[^.]{0,30}"
    r"\b(required|must|needed|redirect|verify|complete|continue|"
    r"wall|prompt|before)\b"
    r"|\b(sign[- ]?in|log[- ]?in) page\b"
    r"|\b(redirected|must|required|needs?)\b[^.]{0,60}"
    r"\b(sign[- ]?in|log[- ]?in)\b",
    re.IGNORECASE)


def looks_blocked(text: str) -> bool:
    """Done summary says a human must act before anything can proceed."""
    text = text or ""
    return bool(BLOCKED_WORDS.search(text)
                or _SIGNIN_WALL.search(text))


_DONE_WORDS = re.compile(
    r"\b(done|finished|complete|saved|sent|success|all set|loaded|showing|open)\b",
    re.IGNORECASE)


def heuristic(kind: str, text: str, options: list[str] | None = None) -> Decision:
    text = (text or "").strip()
    if kind == "pick":
        opts = options or []
        low = text.lower()
        for opt in opts:
            if opt.lower() in low:
                return Decision(opt, "heuristic", "option named in text")
        return Decision(opts[0] if opts else "", "heuristic", "default option")
    if kind == "for_me":
        yes = bool(_COMMAND_VERBS.search(text)) or text.lower().startswith(
            ("swoop", "hey swoop", "please"))
        return Decision(yes, "heuristic")
    if kind == "complete":
        if len(text.split()) < 2:
            return Decision(False, "heuristic", "too short")
        return Decision(not _TRAILING_CUT.search(text), "heuristic")
    if kind == "done":
        return Decision(bool(_DONE_WORDS.search(text))
                        or looks_blocked(text), "heuristic")
    if kind == "risky":
        return Decision(bool(_RISKY.search(text)), "heuristic")
    if kind == "stale":
        return Decision("unchanged" in text.lower()
                        or "same as before" in text.lower(), "heuristic")
    return Decision(False, "heuristic", f"unknown question {kind}")


# ------------------------------------------------------------------- decider
class Decider:
    def __init__(self, provider=None) -> None:
        """provider: a providers.Provider or None for heuristic-only."""
        self.provider = provider

    def ask(self, kind: str, text: str,
            options: list[str] | None = None,
            image_png: bytes | None = None) -> Decision:
        if self.provider is None or self.provider.spec.vendor == "demo":
            return heuristic(kind, text, options)
        try:
            return self._ask_provider(kind, text, options, image_png)
        except Exception as exc:  # network/key trouble: never block on it
            fallback = heuristic(kind, text, options)
            fallback.detail = f"provider failed ({type(exc).__name__}); heuristic"
            return fallback

    def _ask_provider(self, kind: str, text: str,
                      options: list[str] | None,
                      image_png: bytes | None = None) -> Decision:
        if kind == "pick":
            question = ("Pick exactly one of these options: "
                        + ", ".join(options or []))
            schema = '{"choice": "<one option>"}'
        else:
            question = QUESTIONS.get(kind, kind)
            schema = '{"answer": true|false}'
        system = ("You are a fast decision checker. Reply with ONLY a JSON "
                  f"object like {schema}. No other text.")
        user = f"Question: {question}\n\nText:\n{text}"
        if image_png:
            from .providers import Turn
            raw = "".join(self.provider.stream(Turn(
                system=system, user_text=user, image_png=image_png)))
        else:
            raw = self.provider.complete(system, user)
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            raise ValueError("no JSON in decider reply")
        data = json.loads(match.group(0))
        if kind == "pick":
            choice = str(data.get("choice", ""))
            if options and choice not in options:
                raise ValueError("choice not in options")
            return Decision(choice, "provider")
        return Decision(bool(data.get("answer")), "provider")


_STOP = {"open", "go", "to", "the", "a", "an", "and", "in", "on",
         "with", "for", "please", "make", "create", "it", "this"}


def done_looks_verified(request: str, summary: str) -> bool:
    """Cheap local done check: the summary names the request's key
    tokens (app/site/object) -- enough to skip a verifier model
    call. Doubt (low overlap) still goes to the decider."""
    tokens = [t for t in re.findall(r"[a-z0-9][a-z0-9.-]*",
                                    (request or "").lower())
              if t not in _STOP and len(t) > 2]
    if not tokens:
        return False
    low = (summary or "").lower()
    hits = sum(1 for t in tokens if t in low)
    return hits >= max(1, (len(tokens) + 1) // 2)
