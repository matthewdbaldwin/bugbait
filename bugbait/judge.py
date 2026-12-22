"""An optional model rung for `mutate --check --judge` and for `judge-score`: asks a chat model whether a change is observable.

The answer is advice. Nothing here drops, hides or reorders a mutant, and nothing talks to a network unless the caller
passes --judge (or runs judge-score) with BUGBAIT_JUDGE_URL and BUGBAIT_JUDGE_MODEL set.

BUGBAIT_JUDGE_URL    the full endpoint: .../api/chat (Ollama) or .../chat/completions (OpenAI-style), picked by the path
BUGBAIT_JUDGE_MODEL  the model name sent to it
BUGBAIT_JUDGE_TIMEOUT  seconds to wait for one answer (default 120)
"""
import datetime
import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

LABELS = ("equivalent", "killed", "accepted")
CONTEXT_LINES = 3
CLIP = 4000          # characters of OLD, NEW or context sent; a longer text is cut
USAGE = ("--judge needs BUGBAIT_JUDGE_URL (the chat endpoint, ending in /api/chat or /chat/completions) "
         "and BUGBAIT_JUDGE_MODEL (the model name)")

PROMPT = """You judge one small change made to a source file (a "mutant"). Decide whether the change is observable.

observable: some test of the program could tell the old text from the new text, through a return value, output, a
raised error, a side effect or timing.
equivalent: no test of the program's behaviour could tell them apart (for example operands reordered where the order
cannot matter, a branch that can never run, redundant parentheses, an unreachable or redundant statement, a comment or
docstring).

File: {file}

Surrounding lines of the file:
```
{context}
```

Old text:
```
{old}
```

New text:
```
{new}
```

Answer with one JSON object and nothing else: {{"verdict": "equivalent" or "observable", "reason": "one short sentence"}}"""


class JudgeError(Exception):
    """The model could not give a verdict; the message is a short reason. TRANSPORT is true when the endpoint never answered
    (refused, unreachable, timed out); mutate --check --judge stops asking after 2 of these in a row."""

    def __init__(self, message, transport=False):
        super().__init__(message)
        self.transport = transport


class ConfigError(ValueError):
    """BUGBAIT_JUDGE_* is not usable; the message is the usage line."""


def config(env=None):
    """(url, model) from the environment, or ConfigError."""
    env = os.environ if env is None else env
    url, model = (env.get("BUGBAIT_JUDGE_URL") or "").strip(), (env.get("BUGBAIT_JUDGE_MODEL") or "").strip()
    if not url or not model:
        raise ConfigError(USAGE)
    try:
        parts = urllib.parse.urlsplit(url)
        ok = parts.scheme in ("http", "https") and parts.hostname
    except ValueError:
        ok = False
    if not ok:
        raise ConfigError(f"BUGBAIT_JUDGE_URL must be an http:// or https:// URL; {USAGE}")
    if not (parts.path.rstrip("/").endswith("/api/chat") or parts.path.rstrip("/").endswith("/chat/completions")):
        raise ConfigError(f"BUGBAIT_JUDGE_URL's path must end in /api/chat (Ollama) or /chat/completions (OpenAI-style); {USAGE}")
    return url, model


def timeout_from(env=None):
    env = os.environ if env is None else env
    try:
        t = float(env.get("BUGBAIT_JUDGE_TIMEOUT", "120"))
        return t if t > 0 else 120.0
    except ValueError:
        return 120.0


def context_around(text, offset, lines=CONTEXT_LINES):
    """The line holding OFFSET and LINES lines either side, each with its newline."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    offset = max(0, min(offset, len(text)))
    row = text.count("\n", 0, offset)
    all_lines = text.splitlines(keepends=True)
    return "".join(all_lines[max(0, row - lines):row + lines + 1])


def project_path(path):
    """The path to show a model: relative to the project root (the nearest directory with a .git, else one with a package.json)
    when FILE is inside one; else FILE as given if it is relative and stays below where it is; else its basename. Never absolute."""
    real = os.path.realpath(path)
    d = os.path.dirname(real)
    while True:
        if os.path.exists(os.path.join(d, ".git")) or os.path.isfile(os.path.join(d, "package.json")):
            return os.path.relpath(real, d).replace(os.sep, "/")
        if os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    if not os.path.isabs(path) and ".." not in path.replace(os.sep, "/").split("/"):
        return path
    return os.path.basename(path)


def _clip(s):
    return s if len(s) <= CLIP else s[:CLIP] + "\n[...cut]"


def build_prompt(file, old, new, context):
    return PROMPT.format(file=file, context=_clip(context).rstrip("\n"), old=_clip(old), new=_clip(new))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def _post(url, payload, timeout):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise JudgeError(f"HTTP {e.code}")
    except (OSError, http.client.HTTPException) as e:      # URLError, refused, timed out, reset
        why = getattr(e, "reason", None) or e
        raise JudgeError(f"cannot reach the endpoint: {type(why).__name__ if not isinstance(why, str) else why}", transport=True)
    except ValueError:
        raise JudgeError("the request could not be made")


def chat(url, model, prompt, timeout=120.0):
    """One chat turn: the reply text. Ollama's /api/chat or an OpenAI-style /chat/completions, by the URL's path."""
    messages = [{"role": "user", "content": prompt}]
    if urllib.parse.urlsplit(url).path.rstrip("/").endswith("/api/chat"):
        payload = {"model": model, "stream": False, "think": False, "options": {"temperature": 0}, "messages": messages}
    else:
        payload = {"model": model, "stream": False, "temperature": 0, "messages": messages}
    raw = _post(url, payload, timeout)
    try:
        data = json.loads(raw)
        text = data["message"]["content"] if "message" in data else data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        raise JudgeError("the endpoint's answer is not a chat reply")
    if not isinstance(text, str):
        raise JudgeError("the endpoint's answer has no text")
    return text


def parse_reply(text):
    """(verdict, reason) from a reply holding one JSON object, or None. A think block and a code fence are ignored."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("verdict") in ("equivalent", "observable"):
            reason = obj.get("reason")
            reason = " ".join(reason.split()) if isinstance(reason, str) else ""
            return obj["verdict"], reason[:200]
    return None


def ask(url, model, file, old, new, context, timeout=120.0):
    """('equivalent' | 'observable', reason), or JudgeError."""
    got = parse_reply(chat(url, model, build_prompt(file, old, new, context), timeout))
    if got is None:
        raise JudgeError("unparseable")
    return got


def advisory(model, verdict, reason):
    """The one line mutate --check prints under an entry."""
    if verdict == "equivalent":
        return f"   LIKELY-EQUIVALENT ({model}): {reason or 'no reason given'}"
    return f"   LIKELY-OBSERVABLE ({model}): {reason or 'no reason given'}"


def unavailable(why):
    return f"   JUDGE-UNAVAILABLE ({why})"


def score(rows, ask_row):
    """Judge every row with ask_row(row) -> 'equivalent' | 'observable' (JudgeError = unscored) and count against the labels.
    Precision and recall are of 'equivalent' against label == equivalent, over scored rows; None where the denominator is 0."""
    tp = fp = fn = tn = 0
    fp_by = {"killed": 0, "accepted": 0}
    unscored = []
    labels = {k: 0 for k in LABELS}
    for i, row in enumerate(rows, 1):
        labels[row["label"]] += 1
        try:
            pred = ask_row(row)
        except JudgeError as e:
            unscored.append((i, str(e)))
            continue
        eq = row["label"] == "equivalent"
        if pred == "equivalent":
            if eq:
                tp += 1
            else:
                fp += 1
                fp_by[row["label"]] += 1
        elif eq:
            fn += 1
        else:
            tn += 1
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "fp_by_label": fp_by, "unscored": unscored, "labels": labels,
            "scored": tp + fp + fn + tn,
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None}


def fmt_rate(x):
    return "n/a" if x is None else f"{100 * x:.1f}%"


def today():
    return datetime.date.today().isoformat()
