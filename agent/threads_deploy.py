"""
threads_deploy.py — Threads-specific deployment for the Opus 4.8 agent.

Four entrypoints (run as separate steps/processes):
    python threads_deploy.py auth      # one-time: get + store a long-lived token
    python threads_deploy.py refresh   # cron this ~weekly (tokens last 60 days)
    python threads_deploy.py serve      # web-facing: receives mention webhooks
    python threads_deploy.py run        # worker: drains mentions, posts + replies

The model/guard/approval logic lives in social_agent.py (provider-agnostic);
this file is only the Threads plumbing + infrastructure.

Dependencies:  pip install anthropic requests flask
Env vars:
    ANTHROPIC_API_KEY
    THREADS_CLIENT_ID, THREADS_CLIENT_SECRET, THREADS_REDIRECT_URI
    THREADS_WEBHOOK_VERIFY_TOKEN   (any secret string you also enter in the dashboard)
    # THREADS_CLIENT_SECRET doubles as the webhook app secret for signature checks
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import pathlib
import sys
import time

import requests

from social_agent import (
    Inbound, guard, draft_post, draft_reply, approve, load_state, save_state,
)

GRAPH = "https://graph.threads.net"
AUTHORIZE = "https://threads.net/oauth/authorize"
SCOPES = ("threads_basic,threads_content_publish,"
          "threads_read_replies,threads_manage_replies,threads_manage_mentions")
CHAR_LIMIT = 500
TOKEN_STORE = pathlib.Path("threads_token.json")
QUEUE = pathlib.Path("inbound_queue.jsonl")
POST_EVERY_DAY = True
POLL_SECONDS = 30


# --------------------------------------------------------------------------- #
# Token store
# --------------------------------------------------------------------------- #
def save_token(access_token: str, user_id: str, expires_in: int) -> None:
    TOKEN_STORE.write_text(json.dumps({
        "access_token": access_token,
        "user_id": user_id,
        "expires_at": time.time() + int(expires_in),
    }, indent=2))

def load_token() -> dict:
    if not TOKEN_STORE.exists():
        sys.exit("No token. Run:  python threads_deploy.py auth")
    return json.loads(TOKEN_STORE.read_text())


# --------------------------------------------------------------------------- #
# OAuth
# --------------------------------------------------------------------------- #
def cmd_auth() -> None:
    cid = os.environ["THREADS_CLIENT_ID"]
    secret = os.environ["THREADS_CLIENT_SECRET"]
    redirect = os.environ["THREADS_REDIRECT_URI"]

    url = (f"{AUTHORIZE}?client_id={cid}&redirect_uri={redirect}"
           f"&scope={SCOPES}&response_type=code")
    print("\n1) Open this URL, authorize, and copy the `code` from the redirect:\n")
    print(url + "\n")
    code = input("paste code (strip any trailing #_): ").strip().rstrip("#_")

    # short-lived token (1 hour) + user id
    r = requests.post(f"{GRAPH}/oauth/access_token", data={
        "client_id": cid, "client_secret": secret,
        "grant_type": "authorization_code",
        "redirect_uri": redirect, "code": code,
    }, timeout=30)
    r.raise_for_status()
    short = r.json()
    access_token, user_id = short["access_token"], str(short["user_id"])

    # exchange for a long-lived token (60 days)
    r = requests.get(f"{GRAPH}/access_token", params={
        "grant_type": "th_exchange_token",
        "client_secret": secret, "access_token": access_token,
    }, timeout=30)
    r.raise_for_status()
    long = r.json()
    save_token(long["access_token"], user_id, long.get("expires_in", 5184000))
    print(f"\nStored long-lived token for user {user_id}.")


def cmd_refresh() -> None:
    tok = load_token()
    r = requests.get(f"{GRAPH}/refresh_access_token", params={
        "grant_type": "th_refresh_token", "access_token": tok["access_token"],
    }, timeout=30)
    r.raise_for_status()
    out = r.json()
    save_token(out["access_token"], tok["user_id"], out.get("expires_in", 5184000))
    print("Token refreshed.")


def _maybe_refresh(tok: dict) -> dict:
    # Refresh if under ~5 days remaining (long-lived tokens are refreshable
    # after 24h and before expiry).
    if tok["expires_at"] - time.time() < 5 * 86400:
        try:
            cmd_refresh()
            return load_token()
        except Exception as e:
            print("refresh failed:", e)
    return tok


# --------------------------------------------------------------------------- #
# Posting / replying (uses the stored long-lived token)
# --------------------------------------------------------------------------- #
def _publish_container(tok: dict, params: dict) -> str:
    params["access_token"] = tok["access_token"]
    c = requests.post(f"{GRAPH}/v1.0/{tok['user_id']}/threads",
                      params=params, timeout=30)
    c.raise_for_status()
    creation_id = c.json()["id"]
    p = requests.post(f"{GRAPH}/v1.0/{tok['user_id']}/threads_publish",
                      params={"creation_id": creation_id,
                              "access_token": tok["access_token"]}, timeout=30)
    p.raise_for_status()
    return p.json()["id"]

def publish(tok: dict, text: str) -> str:
    return _publish_container(tok, {"media_type": "TEXT", "text": text})

def reply(tok: dict, reply_to_id: str, text: str) -> str:
    return _publish_container(tok, {"media_type": "TEXT", "text": text,
                                    "reply_to_id": reply_to_id})

def fetch_media(tok: dict, media_id: str) -> dict:
    r = requests.get(f"{GRAPH}/v1.0/{media_id}",
                     params={"fields": "id,text,username",
                             "access_token": tok["access_token"]}, timeout=30)
    r.raise_for_status()
    return r.json()


# --------------------------------------------------------------------------- #
# Webhook receiver (Flask) — verifies signature, enqueues mentions
# --------------------------------------------------------------------------- #
def _verify_sig(raw: bytes, header: str) -> bool:
    secret = os.environ["THREADS_CLIENT_SECRET"].encode()
    expected = "sha256=" + hmac.new(secret, raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")

def _extract_mentions(payload: dict):
    """Yield Inbound for each mention. Webhook gives the mentioning post id;
    text may be present or fetched lazily by the worker."""
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") != "mentions":
                continue
            v = change.get("value", {}) or {}
            mid = v.get("media_id") or v.get("post_id") or v.get("id")
            if not mid:
                continue
            yield Inbound(id=str(mid), author=v.get("username", "?"),
                          text=v.get("text", ""), kind="mention")

def _enqueue(item: Inbound) -> None:
    with QUEUE.open("a") as f:
        f.write(json.dumps(item.__dict__) + "\n")

def cmd_serve() -> None:
    from flask import Flask, request, abort
    app = Flask(__name__)

    @app.get("/webhook")
    def verify():
        args = request.args
        if (args.get("hub.mode") == "subscribe"
                and args.get("hub.verify_token") == os.environ["THREADS_WEBHOOK_VERIFY_TOKEN"]):
            return args.get("hub.challenge", ""), 200
        abort(403)

    @app.post("/webhook")
    def receive():
        raw = request.get_data()
        # Signature verification is the webhook analog of "inbound is untrusted":
        # it proves the payload really came from Meta before we act on it.
        if not _verify_sig(raw, request.headers.get("X-Hub-Signature-256", "")):
            abort(403)
        try:
            for item in _extract_mentions(request.get_json(force=True) or {}):
                _enqueue(item)
        except Exception as e:
            print("webhook parse error:", e)
        return "", 200      # ack fast; processing happens in the worker

    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))


# --------------------------------------------------------------------------- #
# Worker — drains the queue, posts daily, replies to mentions
# --------------------------------------------------------------------------- #
def _drain() -> list[Inbound]:
    if not QUEUE.exists():
        return []
    tmp = QUEUE.with_suffix(".processing")
    try:
        os.replace(QUEUE, tmp)          # atomic; new appends start a fresh queue
    except FileNotFoundError:
        return []
    items = [Inbound(**json.loads(l)) for l in tmp.read_text().splitlines() if l.strip()]
    tmp.unlink()
    return items

def cmd_run() -> None:
    tok = load_token()
    state = load_state()
    last_post_day = None

    while True:
        try:
            tok = _maybe_refresh(tok)

            if POST_EVERY_DAY:
                today = time.strftime("%Y-%m-%d")
                if today != last_post_day:
                    text = draft_post(None, CHAR_LIMIT)
                    if approve("POST", text):
                        publish(tok, text)
                        print("posted")
                    last_post_day = today

            seen = set(state["seen"])
            for item in _drain():
                if item.id in seen:
                    continue
                # Mentions sometimes arrive without body text; fetch it.
                if not item.text:
                    try:
                        item.text = fetch_media(tok, item.id).get("text", "")
                    except Exception:
                        pass
                verdict = guard(item.text)
                if verdict["category"] in {"abusive", "spam"} or not verdict["safe"]:
                    print(f"skip {item.id} ({verdict['category']})")
                else:
                    rtext = draft_reply(item, CHAR_LIMIT)
                    if approve("REPLY", rtext, ctx=f"@{item.author}: {item.text[:120]}"):
                        reply(tok, item.id, rtext)
                        print(f"replied to {item.id}")
                seen.add(item.id)
            state["seen"] = list(seen)[-5000:]
            save_state(state)

        except requests.HTTPError as e:
            print("http error:", e)
            time.sleep(60)
        except Exception as e:
            print("error:", e)
        time.sleep(POLL_SECONDS)


# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    cmds = {"auth": cmd_auth, "refresh": cmd_refresh,
            "serve": cmd_serve, "run": cmd_run}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.exit(f"usage: python threads_deploy.py [{' | '.join(cmds)}]")
    cmds[sys.argv[1]]()
