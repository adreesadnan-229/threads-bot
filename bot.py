"""Threads auto-poster for adreesadnan229.

Every day (run by GitHub Actions at 8 PM Pakistan time) it:
  1. Looks in posts.json for a post with today's date (Pakistan time).
  2. If there is none and GEMINI_API_KEY is set, asks Gemini to write a new
     client-focused post (no media).
  3. Publishes it to Threads with the official Threads API.
  4. Records it in state/posted.json so the same day is never posted twice.

Usage:
  python bot.py                 # post today's post
  python bot.py --dry-run       # only show what would be posted
  python bot.py --date 2026-12-17
  python bot.py --refresh-token # print a refreshed long-lived token
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
POSTS_FILE = ROOT / "posts.json"
STATE_FILE = ROOT / "state" / "posted.json"
API = "https://graph.threads.net/v1.0"
PKT = timezone(timedelta(hours=5))
MAX_CHARS = 500

# Public base URL where media/ is served (GitHub Pages of this repo).
MEDIA_BASE_URL = os.environ.get("MEDIA_BASE_URL", "").rstrip("/")
def secret(name):
    """Read a secret, removing stray whitespace / BOM that Windows can add when saving it."""
    return os.environ.get(name, "").replace("﻿", "").strip()


TOKEN = secret("THREADS_ACCESS_TOKEN")
GEMINI_KEY = secret("GEMINI_API_KEY")
GEMINI_MODELS = [m for m in [os.environ.get("GEMINI_MODEL"), "gemini-flash-latest",
                              "gemini-flash-lite-latest"] if m]

PROFILE = """You write Threads posts for Muhammad Adrees, a web developer from Pakistan
who builds websites and online stores for small businesses (WordPress/Elementor,
Shopify, React/Next.js) and AI features (AI receptionist demos, AI automation).
Portfolio: https://adreesadnan-229.github.io
Real recent work you may mention (do not invent other projects, clients or numbers):
- applied-intel.ai (premium site for an AI solutions company; domain connected, email kept working)
- reputeagent.com (marketing agency site: "Get Found. Get Trusted. Get Booked.")
- reputeagent.ai (live AI voice receptionist demo for 6 industries)
- seiretsu-web.vercel.app (5G telecom plans site with comparison table and 4-step activation)
Audience: small business owners in the USA/UK (coaches, salons, local services, Shopify sellers, startups)."""

THEMES = [
    "a common website mistake that loses customers, and the fix",
    "a Shopify store tip that increases sales",
    "why a local business needs a website, not only Instagram",
    "a quick checklist (4-5 points) for a good homepage",
    "how AI (chatbot / AI receptionist / auto follow-up) helps a small business",
    "a short 'client story' style post using one of the real projects",
    "a free offer: comment your link for a free website check",
    "landing page tips for someone launching a product",
    "website speed and mobile-friendliness",
    "a booking website for salons, coaches or clinics",
    "a question to the audience to start a conversation about their business",
]


def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_state(state):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def api(method, path, **params):
    params["access_token"] = TOKEN
    r = requests.request(method, f"{API}/{path}", params=params, timeout=60)
    data = r.json() if r.content else {}
    if r.status_code >= 400 or "error" in data:
        raise RuntimeError(f"Threads API error on {path}: {data.get('error', data)}")
    return data


def wait_ready(container_id, max_wait=300):
    """Videos need processing time; wait until the container is FINISHED."""
    waited = 0
    while waited <= max_wait:
        info = api("GET", container_id, fields="status,error_message")
        status = info.get("status")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Media failed: {info}")
        time.sleep(10)
        waited += 10
    raise RuntimeError("Media took too long to process")


def media_params(filename):
    url = f"{MEDIA_BASE_URL}/media/{filename}"
    if filename.lower().endswith((".mp4", ".mov")):
        return {"media_type": "VIDEO", "video_url": url}
    return {"media_type": "IMAGE", "image_url": url}


def create_container(user_id, text, media, topic):
    if not media:
        params = {"media_type": "TEXT", "text": text}
    elif len(media) == 1:
        params = {**media_params(media[0]), "text": text}
    else:
        children = []
        for f in media[:20]:
            child = api("POST", f"{user_id}/threads", is_carousel_item="true", **media_params(f))
            wait_ready(child["id"])
            children.append(child["id"])
        params = {"media_type": "CAROUSEL", "children": ",".join(children), "text": text}
    if topic:
        try:
            return api("POST", f"{user_id}/threads", topic_tag=topic, **params)["id"]
        except RuntimeError as e:
            print(f"Topic tag not accepted ({e}); posting without topic.")
    return api("POST", f"{user_id}/threads", **params)["id"]


def publish(post):
    me = api("GET", "me", fields="id,username")
    print(f"Posting as @{me['username']}")
    container = create_container(me["id"], post["text"], post.get("media", []), post.get("topic"))
    wait_ready(container)
    time.sleep(5)
    result = api("POST", f"{me['id']}/threads_publish", creation_id=container)
    return result["id"]


def gemini_post(today, recent_texts):
    theme = THEMES[today.toordinal() % len(THEMES)]
    recent = "\n---\n".join(recent_texts[-8:]) or "(none)"
    prompt = f"""{PROFILE}

Write ONE new Threads post about: {theme}.
Rules:
- English, simple words, friendly and confident. Under 420 characters.
- Start with a hook about the business owner's problem, then the solution.
- Use a few emojis and short lines or bullet points.
- End with a call to action: DM me "<ONE KEYWORD IN CAPS>" or comment for a free check.
- Mention at most one real link from the list above, or none.
- No hashtags. No fake numbers, results, reviews or client names.
- Must be clearly different from these recent posts:
{recent}

Reply with ONLY the post text."""
    last_error = None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = requests.post(url, headers={"x-goog-api-key": GEMINI_KEY}, timeout=180,
                              json={"contents": [{"parts": [{"text": prompt}]}]})
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip().strip('"')
            print(f"Post written by {model}")
            return {"date": today.isoformat(), "topic": "Small Business", "media": [], "text": text, "ai": True}
        except (requests.RequestException, KeyError, IndexError) as e:
            print(f"{model} failed: {e}")
            last_error = e
    raise RuntimeError(f"All Gemini models failed: {last_error}")


def refresh_token():
    r = requests.get("https://graph.threads.net/refresh_access_token",
                     params={"grant_type": "th_refresh_token", "access_token": TOKEN}, timeout=60)
    data = r.json()
    if "access_token" not in data:
        sys.exit(f"Refresh failed: {data}")
    print(data["access_token"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--date", help="YYYY-MM-DD (Pakistan date). Default: today")
    ap.add_argument("--refresh-token", action="store_true")
    args = ap.parse_args()

    if args.refresh_token:
        return refresh_token()

    today = (datetime.strptime(args.date, "%Y-%m-%d").date() if args.date
             else datetime.now(PKT).date())
    posts = load_json(POSTS_FILE, {"posts": []})["posts"]
    state = load_json(STATE_FILE, {"posted": []})

    if any(p["date"] == today.isoformat() for p in state["posted"]):
        print(f"Already posted for {today}. Nothing to do.")
        return

    post = next((p for p in posts if p["date"] == today.isoformat()), None)
    if post is None:
        if not GEMINI_KEY:
            print(f"No post planned for {today} and no GEMINI_API_KEY set. Nothing to do.")
            return
        post = gemini_post(today, [p.get("text", "") for p in state["posted"]])

    if len(post["text"]) > MAX_CHARS:
        sys.exit(f"Post is {len(post['text'])} characters; Threads allows {MAX_CHARS}.")

    print(f"--- {today} | topic: {post.get('topic')} | media: {post.get('media') or 'none'}")
    print(post["text"])
    print("---")

    if args.dry_run:
        if TOKEN:
            me = api("GET", "me", fields="id,username")
            print(f"Token OK: connected to @{me['username']}")
        print("Dry run: nothing was posted.")
        return
    if not TOKEN:
        sys.exit("THREADS_ACCESS_TOKEN is not set.")
    if post.get("media") and not MEDIA_BASE_URL:
        sys.exit("MEDIA_BASE_URL is not set (needed for videos/images).")

    thread_id = publish(post)
    state["posted"].append({"date": today.isoformat(), "thread_id": thread_id,
                            "text": post["text"], "ai": post.get("ai", False)})
    save_state(state)
    print(f"Posted! Thread id: {thread_id}")


if __name__ == "__main__":
    main()
