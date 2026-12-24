"""Peidano revived: daily Product Hunt products worth localizing in Iran.

Data routes (legitimate only, no scraping):
1. If PH_API_TOKEN is set: official Product Hunt GraphQL API v2,
   yesterday's posts ordered by votes (real ranking + votesCount).
2. Otherwise / on API failure: official public Atom feed
   https://www.producthunt.com/feed (name, tagline, link; no votes).

Candidates are scored by Gemini for idea quality and Iran
implementability; only the best few are posted to Telegram in Persian.
History is saved only for posts Telegram actually accepted.
"""
import html
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

import requests

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHANNEL_ID = os.environ.get("CHANNEL_ID")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
PH_API_TOKEN = os.environ.get("PH_API_TOKEN")  # optional, official API
CHANNEL_USERNAME = "peidano"

FEED_URL = "https://www.producthunt.com/feed"
API_URL = "https://api.producthunt.com/v2/api/graphql"
HISTORY_FILE = "history.txt"
MAX_POSTS_PER_DAY = 5
MIN_IDEA_SCORE = 6
MIN_IRAN_SCORE = 5
LOOKBACK_DAYS = 3
USER_AGENT = "PeidanoBot/2.0 (personal Telegram channel; RSS reader)"

model = None
if GEMINI_API_KEY:
    import google.generativeai as genai

    genai.configure(api_key=GEMINI_API_KEY)
    model = genai.GenerativeModel("gemini-3.5-flash-lite")


# ---------- history ----------
def load_history():
    seen = set()
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split("\t")
                if len(parts) >= 2:
                    seen.add(parts[1])
    return seen


def append_history(rows):
    """rows: list of (status, product_id, title). One git push at end."""
    if not rows:
        return
    lines = []
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, encoding="utf-8") as f:
            lines = f.read().splitlines()
    lines += [f"{s}\t{pid}\t{title}" for s, pid, title in rows]
    lines = lines[-5000:]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    for attempt in range(3):
        subprocess.run(["git", "config", "--global", "user.email", "bot@github.com"])
        subprocess.run(["git", "config", "--global", "user.name", "Peidano Bot"])
        subprocess.run(["git", "add", HISTORY_FILE])
        subprocess.run(["git", "commit", "-m", "Update history"])
        push = subprocess.run(["git", "push"], capture_output=True, text=True)
        if push.returncode == 0:
            return
        print(f"history push failed (attempt {attempt + 1}), rebasing...")
        subprocess.run(["git", "pull", "--rebase"], capture_output=True, text=True)
        time.sleep(3)
    print("WARNING: history push failed after retries")


# ---------- data routes ----------
def parse_atom_feed(xml_text):
    """Parse Product Hunt Atom feed into product dicts."""
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(xml_text)
    products = []
    for entry in root.findall("a:entry", ns):
        title = (entry.findtext("a:title", "", ns) or "").strip()
        pid = (entry.findtext("a:id", "", ns) or "").strip()
        published = (entry.findtext("a:published", "", ns) or "").strip()
        content = entry.findtext("a:content", "", ns) or ""
        # content html: <p>tagline</p><p><a href=discussion>..</a>|<a href=link>
        tagline = ""
        m = re.search(r"<p>\s*(.*?)\s*</p>", content, re.S)
        if m:
            tagline = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        link = ""
        m = re.search(r'href="([^"]*producthunt\.com/products/[^"]*)"', content)
        if m:
            link = html.unescape(m.group(1)).split("?")[0]
        if title and pid:
            products.append({
                "id": pid, "name": title, "tagline": tagline,
                "url": link, "website": "", "votes": None,
                "published": published, "topics": [],
            })
    return products


def fetch_feed():
    r = requests.get(FEED_URL, headers={"User-Agent": USER_AGENT}, timeout=30)
    r.raise_for_status()
    return parse_atom_feed(r.text)


def fetch_api():
    """Official GraphQL API: recent posts ordered by votes."""
    after = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS))
    query = """
    query ($after: DateTime!) {
      posts(order: VOTES, first: 20, postedAfter: $after) {
        edges { node {
          id name tagline votesCount commentsCount url website createdAt
          topics(first: 3) { edges { node { slug } } }
        } }
      }
    }"""
    r = requests.post(
        API_URL,
        json={"query": query, "variables": {"after": after.isoformat()}},
        headers={"Authorization": f"Bearer {PH_API_TOKEN}",
                 "User-Agent": USER_AGENT},
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    if data.get("errors"):
        raise RuntimeError(f"PH API errors: {data['errors']}")
    products = []
    for edge in data["data"]["posts"]["edges"]:
        n = edge["node"]
        products.append({
            "id": f"ph-{n['id']}", "name": n["name"],
            "tagline": n.get("tagline") or "", "url": n.get("url") or "",
            "website": n.get("website") or "", "votes": n.get("votesCount"),
            "published": n.get("createdAt") or "",
            "topics": [e["node"]["slug"]
                       for e in n.get("topics", {}).get("edges", [])],
        })
    return products


def recent_enough(product):
    raw = product.get("published") or ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    return dt >= datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)


# ---------- AI scoring + writing ----------
def score_product(p):
    if model is None:
        return {"idea": 7, "iran": 6}
    prompt = f"""محصول Product Hunt:
نام: {p['name']}
توضیح: {p['tagline']}
موضوع‌ها: {', '.join(p['topics'])}

هدف کانال: پیدا کردن ایده‌هایی که می‌شود در ایران پیاده‌سازی/بومی‌سازی کرد.
دو امتیاز از ۱۰ بده:
idea = تازگی و جذابیت خود ایده و محصول
iran = قابلیت ساخت و استفاده در ایران (بدون نیاز به زیرساخت/مجوز/پرداخت خارجیِ دست‌نیافتنی، بازار ایرانی داشته باشد، نمونه‌ی جاافتاده‌ی ایرانی نداشته باشد)
محصول‌های غول‌های فناوری، ابزار خیلی تخصصیِ بی‌بازار در ایران، و ایده‌های وابسته به قانون/بانک خارجی امتیاز iran پایین می‌گیرند.
فقط JSON برگردان: {{"idea": عدد, "iran": عدد}}"""
    try:
        text = model.generate_content(prompt).text
        m = re.search(r"\{.*\}", text, re.S)
        data = json.loads(m.group(0))
        return {"idea": float(data["idea"]), "iran": float(data["iran"])}
    except Exception as e:
        print(f"score failed for {p['name']}: {e}")
        return {"idea": 0, "iran": 0}


def write_post(p):
    votes_line = f"رأی در Product Hunt: {p['votes']}" if p.get("votes") else ""
    if model is None:
        body = p["tagline"]
    else:
        prompt = f"""تو سردبیر کانال فارسی Peidano هستی؛ کانال ایده‌های محصولی دنیا برای اجرا در ایران.
محصول: {p['name']}
توضیح رسمی: {p['tagline']}
{votes_line}

با همین اطلاعات محدود بنویس؛ هیچ عدد یا واقعیتی خارج از ورودی نساز و اگر چیزی را نمی‌دانی حدس قطعی نزن.
قالب دقیق:
**{p['name']}**
یک جمله: این محصول چیست و چه مشکلی را حل می‌کند.
💡 چرا جالب است: ۲ جمله.
🇮🇷 فرصت در ایران: ۲ جمله درباره‌ی نسخه‌ی ایرانی و بازارش.
⚠️ مانع اصلی: ۱ جمله.
فارسی روان، بدون هشتگ، بدون لینک."""
        try:
            body = model.generate_content(prompt).text.strip()
        except Exception as e:
            print(f"write failed for {p['name']}: {e}")
            body = f"**{p['name']}**\n{p['tagline']}"
    links = f"\n\n[Product Hunt]({p['url']})" if p["url"] else ""
    if p.get("website"):
        links += f" | [وب‌سایت]({p['website']})"
    return f"{body}{links}\n@{CHANNEL_USERNAME}"


# ---------- telegram ----------
def send_to_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for parse_mode in ("Markdown", None):
        payload = {"chat_id": CHANNEL_ID, "text": text[:4096]}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        try:
            r = requests.post(url, json=payload, timeout=30)
            if r.ok and r.json().get("ok"):
                return True
            print(f"telegram rejected (parse_mode={parse_mode}): {r.text[:200]}")
        except requests.RequestException as e:
            print(f"telegram error: {e}")
            return False
    return False


# ---------- main ----------
def main():
    seen = load_history()
    products, source = [], "feed"
    if PH_API_TOKEN:
        try:
            products, source = fetch_api(), "api"
        except Exception as e:
            print(f"PH API failed, falling back to feed: {e}")
    if not products:
        products = fetch_feed()
    print(f"source={source} fetched={len(products)}")

    candidates = [p for p in products
                  if p["id"] not in seen and recent_enough(p)]
    print(f"new candidates={len(candidates)}")

    scored = []
    for p in candidates:
        s = score_product(p)
        p.update(s)
        print(f"  {p['name']}: idea={s['idea']} iran={s['iran']} votes={p['votes']}")
        scored.append(p)
        time.sleep(1)

    accepted = [p for p in scored
                if p["idea"] >= MIN_IDEA_SCORE and p["iran"] >= MIN_IRAN_SCORE]
    accepted.sort(key=lambda p: (p["idea"] + p["iran"], p["votes"] or 0),
                  reverse=True)
    selected = accepted[:MAX_POSTS_PER_DAY]
    rejected = [p for p in scored if p not in selected]

    rows = [("REJECTED", p["id"], p["name"]) for p in rejected]
    for p in selected:
        if send_to_telegram(write_post(p)):
            rows.append(("SENT", p["id"], p["name"]))
            print(f"sent: {p['name']}")
        else:
            print(f"send failed, will retry next run: {p['name']}")
        time.sleep(3)
    append_history(rows)
    print(f"done: sent={sum(1 for r in rows if r[0]=='SENT')} "
          f"rejected={len(rejected)}")


if __name__ == "__main__":
    main()
