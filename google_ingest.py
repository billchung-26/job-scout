#!/usr/bin/env python3
"""Ingest Google Careers alert e-mails that a Claude session fetched with the Gmail connector.

    python3 google_ingest.py --pending ID [ID ...]      # print the ids NOT ingested yet (fetch only those)
    python3 google_ingest.py ID [ID ...] [--push] [--refresh]

Why it reads Claude Code's own files: the Gmail connector hands the e-mail (60-70k characters) to the
session, not to a script. Depending on size, Claude Code either saves that result under
~/.claude/projects/*/<session>/tool-results/ or keeps it inline in the session transcript (.jsonl).
Retyping the HTML by hand would corrupt it, so we look it up by message id in both places. This depends
on Claude Code's storage layout; if it changes, ids are reported "not found" and nothing is modified.
Only messages whose sender is careers-noreply@google.com are accepted.

Parsing and the job store live in google_email.py. This file adds the list of ingested message ids
(google_ingested.yaml), pruned after google_email.RETAIN_DAYS so it cannot grow without limit.
"""
import glob
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

import yaml

import google_email

HERE = os.path.dirname(os.path.abspath(__file__))
DONE = os.path.join(HERE, "google_ingested.yaml")
SENDER = "careers-noreply@google.com"
PROJECTS = os.path.expanduser("~/.claude/projects")
LOOKBACK_SECONDS = 2 * 86400   # only files written recently: the e-mail was just fetched


def load_done():
    if not os.path.exists(DONE):
        return {}
    with open(DONE) as f:
        return {str(k): str(v) for k, v in ((yaml.safe_load(f) or {}).get("ingested") or {}).items()}


def save_done(done):
    cutoff = (date.today() - timedelta(days=google_email.RETAIN_DAYS)).isoformat()
    done = {k: v for k, v in done.items() if v >= cutoff}
    with open(DONE, "w") as f:
        f.write("# Google alert e-mails already ingested (message id: e-mail date). Written by google_ingest.py;\n"
                "# entries older than %d days are pruned.\n" % google_email.RETAIN_DAYS)
        yaml.safe_dump({"ingested": done}, f, sort_keys=True)


def _messages(text):
    """Gmail get_thread/get_message JSON -> message dicts; [] for anything else."""
    try:
        d = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(d, dict):
        return []
    return d.get("messages") or ([d] if "htmlBody" in d else [])


def _tool_result_texts(path, ids):
    """Yield candidate JSON strings from one saved result file or one transcript (read line by line)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        if path.endswith(".txt"):
            yield f.read()
            return
        for line in f:
            if "htmlBody" not in line or not any(i in line for i in ids):
                continue
            try:
                content = json.loads(line)["message"]["content"]
            except (ValueError, KeyError, TypeError):
                continue
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                c = block.get("content")
                if isinstance(c, str):
                    yield c
                else:
                    for part in c or []:
                        if isinstance(part, dict) and part.get("text"):
                            yield part["text"]


def find(ids):
    """-> {message id: message dict with htmlBody}"""
    paths = glob.glob(PROJECTS + "/*/*.jsonl") + glob.glob(PROJECTS + "/*/*/tool-results/*get_*.txt") \
        + glob.glob(PROJECTS + "/*/*/subagents/*.jsonl")
    recent = [p for p in paths if time.time() - os.path.getmtime(p) < LOOKBACK_SECONDS]
    found = {}
    for p in sorted(recent, key=os.path.getmtime, reverse=True):
        want = [i for i in ids if i not in found]
        if not want:
            break
        for text in _tool_result_texts(p, want):
            for m in _messages(text):
                if m.get("id") in want and m.get("htmlBody") and SENDER in m.get("sender", ""):
                    found[m["id"]] = m
    return found


def push(n_added):
    g = lambda *x: subprocess.run(["git", "-C", HERE] + list(x), check=True)
    files = [os.path.basename(google_email.STORE), os.path.basename(DONE)]
    g("add", *files)
    if subprocess.run(["git", "-C", HERE, "diff", "--cached", "--quiet", "--"] + files).returncode:
        g("commit", "-q", "-m", "Google alerts: ingest %d new job(s)" % n_added, "--", *files)
    g("pull", "--rebase", "--autostash", "-q")
    g("push", "-q")
    print("pushed")


def main(argv):
    flags = {a for a in argv if a.startswith("--")}
    ids = [a for a in argv if not a.startswith("--")]
    if not ids or flags - {"--pending", "--push", "--refresh"}:
        print(__doc__)
        return 2
    done = load_done()
    if "--pending" in flags:
        print(" ".join(i for i in ids if i not in done) or "(none pending)")
        return 0
    if "--push" in flags:   # take the bot's newest commits first so we merge into the current store
        subprocess.run(["git", "-C", HERE, "pull", "--rebase", "--autostash", "-q"], check=True)
    found = find(ids)
    missing = [i for i in ids if i not in found]
    if missing:
        print("Could not find the e-mail content for: %s.\nNothing was changed. Fetch each one with the Gmail "
              "get_thread tool (messageFormat FULL_CONTENT), then run this command again." % ", ".join(missing))
        return 1
    total = 0
    # Oldest first, so the newest e-mail's details win. Parse everything before writing anything.
    msgs = sorted(found.values(), key=lambda m: m["date"])
    parsed = [(m, datetime.strptime(m["date"][:10], "%Y-%m-%d").date()) for m in msgs]
    parsed = [(m, day, google_email.parse(m["htmlBody"], day)) for m, day in parsed]
    empty = [m["id"] for m, _, jobs in parsed if not jobs]
    if empty:
        print("No jobs could be read from: %s. Google may have changed the e-mail layout "
              "(see _JOB in google_email.py). Nothing was changed." % ", ".join(empty))
        return 1
    for m, day, jobs in parsed:
        store, added = google_email.merge(jobs, date.today())
        google_email.save_store(store)
        done[m["id"]] = day.isoformat()
        total += added
        print("%s (%s): %d jobs, %d new, %d in store" % (m["id"], day, len(jobs), added, len(store)))
    save_done(done)
    print("total new: %d" % total)
    if "--push" in flags:
        push(total)
    if "--refresh" in flags:
        if total:
            import mark_applied
            mark_applied._dispatch_daily()
        else:
            print("no new jobs: daily run not requested")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
