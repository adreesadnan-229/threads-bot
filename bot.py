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
from datetime import date, datetime, timedelta, timezone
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

PROJECTS_FILE = ROOT / "projects.json"
AI_START = date(2027, 1, 7)  # first day without a planned post

PROFILE = """You are Muhammad Adrees writing your own Threads post. You are a web developer
from Pakistan with 3+ years of experience. You build websites, online stores and web apps
(WordPress/Elementor, WooCommerce, Shopify, React/Next.js) and AI automations for small
businesses, mostly clients in the USA and UK. Portfolio: adreesadnan-229.github.io"""

# One style per day; 7 styles x 12 projects never line up the same way for 84 days.
STYLES = [
    "Behind the scenes: say what you built and one decision you made while building it, and why.",
    "Share one practical tip for business owners, using this project as your example.",
    "Describe the problem the client needed solved and how the site handles it.",
    "A short, honest reflection on what makes this kind of website work for a business.",
    "Open with a genuine question to business owners related to this project, then briefly show it.",
    "Explain one feature of this project in plain words and say what kind of business it would help.",
    "Write it like a quick update from your work week: what you have been working on and what you like about it.",
]

AI_WORDS = ("elevate, unlock, game-changer, seamless, seamlessly, delve, leverage, supercharge, "
            "revolutionize, in today's digital world, look no further, take it to the next level, "
            "here's the thing, let's dive in")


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


def topic_for(project, n):
    kind = (project["type"] + " " + project["name"]).lower()
    if "shopify" in kind:
        return "Shopify"
    if "ai" in kind.split() or "automation" in kind or "voice" in kind:
        return "AI"
    return ["Web Design", "Web Development", "Small Business"][n % 3]


def check_post(text, project):
    """Return a reason if the AI text is not safe to publish, else None."""
    if len(text) < 150:
        return f"too short ({len(text)} chars)"
    if len(text) > MAX_CHARS:
        return f"too long ({len(text)} chars)"
    if project["link"] and project["link"].lower() not in text.lower():
        return "project link missing"
    if not text.rstrip().endswith((".", "!", "?", ")")):
        return "looks cut off"
    banned = [w.strip() for w in AI_WORDS.split(",")]
    hit = next((w for w in banned if w and w in text.lower()), None)
    if hit:
        return f"uses '{hit}'"
    return None


def gemini_post(today, recent_texts):
    projects = load_json(PROJECTS_FILE, {"projects": []})["projects"]
    n = max((today - AI_START).days, 0)
    project = projects[n % len(projects)]
    style = STYLES[n % len(STYLES)]
    recent = "\n---\n".join(recent_texts[-6:]) or "(none)"
    link_rule = (f"Include the link {project['link']} once, naturally in a sentence."
                 if project["link"] else "This project has no public link; do not add one.")
    prompt = f"""{PROFILE}

Today's post is about this real project of yours:
- Name: {project['name']}
- What it is: {project['type']} for {project['client']}
- Facts: {project['facts']}

Approach: {style}

How to write it:
- Plain, professional English, first person, like a real developer talking to business owners.
  Natural and a little conversational, not salesy. Use contractions (I'm, it's, don't).
- 2 to 4 short paragraphs, between 200 and 380 characters in total.
- No bullet lists. At most one emoji, and often none. No hashtags. Do not use the "—" dash.
- Never use these words or phrases: {AI_WORDS}.
- Only use the facts above. Do not invent numbers, results, dates, client names, quotes or events.
- {link_rule}
- End with a soft, natural invitation that is different each day, for example offering to help
  someone with a similar site, or asking them to send a message. Do not use a "DM me KEYWORD" format.
- The opening line must be different from these recent posts:
{recent}

Reply with ONLY the post text."""
    last_error = None
    attempts = [m for m in GEMINI_MODELS for _ in range(2)]  # each model gets 2 tries
    for model in attempts:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = requests.post(url, headers={"x-goog-api-key": GEMINI_KEY}, timeout=180,
                              json={"contents": [{"parts": [{"text": prompt}]}]})
            r.raise_for_status()
            parts = r.json()["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts).strip().strip('"')
            text = text.replace(" — ", ", ").replace("—", ", ")
            problem = check_post(text, project)
            if problem:
                print(f"{model} gave an unusable post ({problem}); trying again.")
                last_error = problem
                continue
            print(f"Post written by {model} | project: {project['name']} | style #{n % len(STYLES) + 1}")
            image = project.get("image")
            media = [image] if image and (ROOT / "media" / image).exists() else []
            return {"date": today.isoformat(), "topic": topic_for(project, n), "media": media,
                    "text": text, "ai": True}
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
        if today < AI_START:
            print(f"No post planned for {today}, and AI posts only start on {AI_START}. Nothing to do.")
            return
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
