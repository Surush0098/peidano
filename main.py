"""Peidano: daily Product Hunt products worth localizing in Iran.

Research context (2026): roughly 600-1200 products launch on Product Hunt
per day, but only ~29-32 (~3%) are "featured". A product ranked #200 can
still be far more localizable in Iran than #2, so Soroush chose to examine
the TOP 300 products by votes each day, featured or not.

Data route (official API only, no scraping, no RSS fallback):
official Product Hunt GraphQL API v2 (free developer token in
PH_API_TOKEN): posts from the last COMPLETED Product Hunt day (Pacific
time, day starts 00:01 PT), ordered by VOTES, cursor-paginated until
300 products are collected. If the token is missing or the API fails,
the bot logs a clear error and exits without posting anything.

Two-stage Gemini screening (free tier ~15 RPM / ~500 RPD, shared):
stage 1 screens batches of 25 with a generous absolute rubric;
stage 2 scores survivors individually with the strict absolute rubric.
EVERY product above the final threshold is posted to Telegram in
Persian (at most top 10/day by combined score, held-back logged).
History is saved only for posts Telegram actually accepted and for
genuinely rejected products; a product whose Gemini scoring failed
(e.g. invalid API key) is never written to history as REJECTED, so
it is reconsidered on the next run instead of poisoning history.

Selected posts: the English product name at the top links to a
Telegraph page (image + dedicated EXPANDED Persian explanation,
much fuller than the short Telegram post; Soroush 2026-12-24);
on Telegraph failure the post falls back to the plain bold name.
Products appearing in both selected posts and the Top-9 digest
share one expanded explanation and one Telegraph page per run. One Telegraph
account is shared per run between selected posts and the digest.

Daily Top-9 digest (daily mode only): after the normal selected posts,
one Telegram message lists the day's top 9 products by votes, each name
linking to a Telegraph (telegra.ph) page with image + full Persian
explanation (Telegram Instant View). daily/<PH-date>.md is still
committed in the same end-of-run push as a backup archive. Telegraph
account is created fresh per run unless TELEGRAPH_ACCESS_TOKEN is set
(token kept in memory only, never logged); on Telegraph failure the
digest name falls back to the Product Hunt URL.

Run modes (PEIDANO_MODE): all (default), digest (Top-9 only, noon
Tehran; skips screening/scoring/selected, writes no history rows),
selected (selected Iran posts only, 14:00 Tehran; skips digest).
Backfill ignores mode. Selected cap 10 is a maximum, not a quota:
only products above idea>=7/iran>=6 are sent, fewer if fewer pass.

Backfill mode (PEIDANO_BACKFILL=2026): before daily runs start, examine
the top 25 products by votes from each COMPLETED month of that year
(Jan..Nov when run in Dec 2026; ~275 candidates), run the exact same
two-stage screening/scoring/threshold, and SEND the best (safety cap
30 posts) to the channel as a curated best-of-year. Real sending
unless PEIDANO_DRY_RUN=1.
"""
import json
import os
import re
import subprocess
import time as time_module
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHANNEL_ID = os.environ.get("CHANNEL_ID")
GEMINI_API_KEY = (os.environ.get("PEIDANO_GEMINI_API_KEY")
                  or os.environ.get("GEMINI_API_KEY"))
PH_API_TOKEN = os.environ.get("PH_API_TOKEN")  # required, official API
CHANNEL_USERNAME = "peidano"

API_URL = "https://api.producthunt.com/v2/api/graphql"
HISTORY_FILE = "history.txt"
MAX_POSTS_PER_DAY = 10  # at most top 10/day by combined score
MIN_IDEA_SCORE = 7
MIN_IRAN_SCORE = 6
TOP_PRODUCTS_BY_VOTES = 300  # Soroush's choice: examine top 300, not just featured
SCREEN_BATCH_SIZE = 25       # products per stage-1 Gemini call
MAX_SURVIVORS = 60           # cap for stage-2 individual scoring
SCREEN_MIN_IDEA = 5          # generous stage-1 keep threshold (final: 7/6)
SCREEN_MIN_IRAN = 4
PEIDANO_DATE = os.environ.get("PEIDANO_DATE", "").strip()  # YYYY-MM-DD, PH Pacific day
PEIDANO_BACKFILL = os.environ.get("PEIDANO_BACKFILL", "").strip()  # e.g. "2026"
PEIDANO_MODE = os.environ.get("PEIDANO_MODE", "all").strip().lower() or "all"
BACKFILL_TOP_PER_MONTH = 25
BACKFILL_MAX_SURVIVORS = 80   # stage-2 cap in backfill mode (daily: 60)
BACKFILL_MAX_POSTS = 30       # safety cap for the whole backfill run
DIGEST_TOP_N = 9              # daily Top-9-by-votes digest (Soroush)
REPO_BLOB_BASE = "https://github.com/Surush0098/peidano/blob/main"
TELEGRAPH_API = "https://api.telegra.ph"
TELEGRAPH_ACCESS_TOKEN = os.environ.get("TELEGRAPH_ACCESS_TOKEN", "").strip()
DRY_RUN = os.environ.get("PEIDANO_DRY_RUN", "").strip() in ("1", "true", "True")
LOOKBACK_DAYS = 3
USER_AGENT = "PeidanoBot/2.0 (personal Telegram channel)"

model = None
if GEMINI_API_KEY:
    import google.generativeai as genai

    genai.configure(api_key=GEMINI_API_KEY)
    model = genai.GenerativeModel("gemini-3.5-flash-lite")


# ---------- Gemini rate limiting ----------
# Free tier is roughly 15 requests/minute and ~500/day, shared across
# Soroush's bots. Stay safely under it: at most ~9 calls/minute.
class RateLimiter:
    def __init__(self, min_interval=6.5, clock=None, sleep=None):
        self.min_interval = min_interval
        self.clock = clock or time_module.monotonic
        self.sleep = sleep or time_module.sleep
        self.last_call_at = None
        self.call_count = 0

    def wait(self):
        now = self.clock()
        if self.last_call_at is not None:
            delay = self.min_interval - (now - self.last_call_at)
            if delay > 0:
                self.sleep(delay)
                now = self.clock()
        self.last_call_at = now
        self.call_count += 1


GEMINI_LIMITER = RateLimiter()


def gemini_generate(prompt, temperature=0.1):
    """One Gemini call through the rate limiter, retrying 429s."""
    last_error = None
    for attempt in range(4):
        GEMINI_LIMITER.wait()
        try:
            return model.generate_content(
                prompt,
                generation_config={"temperature": temperature},
            ).text
        except Exception as e:  # SDK raises various error types
            last_error = e
            msg = str(e).lower()
            if "429" in msg or "resource" in msg and "exhaust" in msg or "quota" in msg:
                backoff = 15 * (2 ** attempt)
                print(f"Gemini rate limited (attempt {attempt + 1}), "
                      f"waiting {backoff}s...")
                time_module.sleep(backoff)
                continue
            raise
    raise last_error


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


def append_history(rows, extra_files=()):
    """rows: list of (status, product_id, title). One git push at end.

    extra_files (e.g. the daily Top-9 markdown) ride along in the same
    commit. Returns True when the push succeeded (or nothing to do).
    """
    if not rows and not extra_files:
        return True
    if rows:
        lines = []
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, encoding="utf-8") as f:
                lines = f.read().splitlines()
        lines += [f"{s}\t{pid}\t{title}" for s, pid, title in rows]
        lines = lines[-5000:]
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    message = ("Update history and daily digest" if extra_files
               else "Update history")
    for attempt in range(3):
        subprocess.run(["git", "config", "--global", "user.email", "bot@github.com"])
        subprocess.run(["git", "config", "--global", "user.name", "Peidano Bot"])
        subprocess.run(["git", "add", HISTORY_FILE, *extra_files])
        subprocess.run(["git", "commit", "-m", message])
        push = subprocess.run(["git", "push"], capture_output=True, text=True)
        if push.returncode == 0:
            return True
        print(f"history push failed (attempt {attempt + 1}), rebasing...")
        subprocess.run(["git", "pull", "--rebase"], capture_output=True, text=True)
        time_module.sleep(3)
    print("WARNING: history push failed after retries")
    return False


# ---------- Product Hunt API ----------
PACIFIC = ZoneInfo("America/Los_Angeles")


def last_completed_ph_day_window(now=None):
    """[start, end) of the last completed Product Hunt day, Pacific time.

    The PH day starts at 00:01 PT. If it is currently, say, 12:00 Tehran
    (= 00:30 PT), the last completed PH day is yesterday PT:
    [yesterday 00:01 PT, today 00:01 PT). Returns aware datetimes.
    """
    now_pt = (now or datetime.now(timezone.utc)).astimezone(PACIFIC)
    today_start = datetime.combine(now_pt.date(), time(0, 1), tzinfo=PACIFIC)
    if now_pt < today_start:  # before 00:01 PT: PH day hasn't rolled yet
        today_start -= timedelta(days=1)
    return today_start - timedelta(days=1), today_start


def ph_day_window(date_str):
    """[start, end) for one Product Hunt Pacific day, YYYY-MM-DD."""
    day = date.fromisoformat(date_str)
    start = datetime.combine(day, time(0, 1), tzinfo=PACIFIC)
    return start, start + timedelta(days=1)


def _product_image(node):
    """Best image URL: first image media, else thumbnail."""
    for m in node.get("media") or []:
        if m.get("type") == "image" and m.get("url"):
            return m["url"]
    thumb = node.get("thumbnail") or {}
    return thumb.get("url") or ""


def fetch_api_window(start, end, limit):
    """Top `limit` posts by votes in [start, end), cursor-paginated."""
    query = """
    query ($after: DateTime!, $before: DateTime!, $cursor: String) {
      posts(order: VOTES, first: 50, after: $cursor,
            postedAfter: $after, postedBefore: $before) {
        pageInfo { hasNextPage endCursor }
        edges { node {
          id name slug tagline votesCount commentsCount url website
          createdAt featuredAt
          thumbnail { url }
          media { type url }
          topics(first: 3) { edges { node { slug } } }
        } }
      }
    }"""
    products, cursor = [], None
    for _page in range(10):
        if len(products) >= limit:
            break
        variables = {"after": start.isoformat(), "before": end.isoformat(),
                     "cursor": cursor}
        r = requests.post(
            API_URL,
            json={"query": query, "variables": variables},
            headers={"Authorization": f"Bearer {PH_API_TOKEN}",
                     "User-Agent": USER_AGENT},
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("errors"):
            raise RuntimeError(f"PH API errors: {data['errors']}")
        conn = data["data"]["posts"]
        for edge in conn["edges"]:
            n = edge["node"]
            products.append({
                "id": f"ph-{n['id']}", "name": n["name"],
                "slug": n.get("slug") or "",
                "tagline": n.get("tagline") or "", "url": n.get("url") or "",
                "website": n.get("website") or "",
                "votes": n.get("votesCount"),
                "comments": n.get("commentsCount"),
                "published": n.get("createdAt") or "",
                "featured_at": n.get("featuredAt") or "",
                "topics": [e["node"]["slug"]
                           for e in n.get("topics", {}).get("edges", [])],
                "image": _product_image(n),
            })
        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
    return products[:limit]


def fetch_api():
    """Daily mode: TOP 300 posts by votes from the last completed
    Product Hunt day (Pacific), featured or not. ~600-1200 products
    launch daily and only ~30 are featured; a #200 product can be
    more localizable in Iran than #2, so the pool is top 300 by votes.
    """
    if PEIDANO_DATE:
        start, end = ph_day_window(PEIDANO_DATE)
        print(f"TEST MODE: fetching PH day {PEIDANO_DATE}")
    else:
        start, end = last_completed_ph_day_window()
    print(f"PH day window (PT): {start.isoformat()} .. {end.isoformat()}")
    return fetch_api_window(start, end, TOP_PRODUCTS_BY_VOTES)


def completed_month_windows(year, now=None):
    """[(label, start, end)] for each completed month of `year` (PT).

    Month window is [1st 00:01 PT, next month 1st 00:01 PT), matching
    the Product Hunt day boundary. For the current year only months
    fully in the past are included (run in Dec 2026 -> Jan..Nov).
    """
    now_pt = (now or datetime.now(timezone.utc)).astimezone(PACIFIC)
    if year > now_pt.year:
        return []
    last_month = 12 if year < now_pt.year else now_pt.month - 1
    windows = []
    for month in range(1, last_month + 1):
        start = datetime(year, month, 1, 0, 1, tzinfo=PACIFIC)
        end = (datetime(year + 1, 1, 1, 0, 1, tzinfo=PACIFIC)
               if month == 12 else
               datetime(year, month + 1, 1, 0, 1, tzinfo=PACIFIC))
        windows.append((f"{year}-{month:02d}", start, end))
    return windows


def fetch_backfill(year):
    """Top 25 by votes from each completed month of `year`, deduped."""
    windows = completed_month_windows(year)
    if not windows:
        raise RuntimeError(f"no completed months in {year} yet")
    print(f"BACKFILL {year}: {len(windows)} completed months "
          f"({windows[0][0]}..{windows[-1][0]}), "
          f"top {BACKFILL_TOP_PER_MONTH} by votes each")
    products, seen_keys = [], set()
    for label, start, end in windows:
        month_products = fetch_api_window(start, end, BACKFILL_TOP_PER_MONTH)
        kept = 0
        for prod in month_products:
            key = prod.get("slug") or prod["id"]
            if key in seen_keys or prod["id"] in seen_keys:
                continue
            seen_keys.add(key)
            seen_keys.add(prod["id"])
            prod["backfill_month"] = label
            products.append(prod)
            kept += 1
        print(f"  {label}: fetched={len(month_products)} kept={kept}")
    print(f"backfill candidates after dedupe: {len(products)}")
    return products


def recent_enough(product):
    raw = product.get("published") or ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    return dt >= datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)


# ---------- AI screening + scoring + writing ----------
# Strict Iran rubric (Soroush, 2026-12-24): merely being buildable in Iran
# is NOT enough. A high iran score requires the Iranian version to be
# innovative there AND users to have a real reason to choose it over the
# foreign original.
IRAN_RUBRIC = """معیار iran (ارزش ساخت نسخه‌ی ایرانی؛ سخت‌گیرانه):
صرفاً «قابل ساخت بودن در ایران» کافی نیست و نمره‌ی بالا نمی‌گیرد. نمره‌ی بالا فقط وقتی است که
نسخه‌ی ایرانی در ایران نوآورانه باشد، نمونه‌ی جاافتاده‌ی ایرانی نداشته باشد و کاربر ایرانی
دلیل واقعی داشته باشد نسخه‌ی ایرانی را به نسخه‌ی خارجی ترجیح دهد؛ مثلاً نسخه‌ی خارجی در ایران
قابل استفاده نیست (پرداخت، تحریم، زبان، نیاز به داده/سرویس محلی) یا محصول ذاتاً به بومی‌سازی
نیاز دارد (محتوای فارسی، مقررات ایران، سرویس‌های محلی).
۹-۱۰: در ایران نوآورانه و بدون نمونه‌ی جاافتاده‌ی ایرانی؛ نسخه‌ی خارجی در ایران عملاً قابل
استفاده نیست یا محصول ذاتاً بومی‌سازی می‌خواهد، پس کاربر نسخه‌ی ایرانی را انتخاب می‌کند.
۷-۸: نمونه‌ی ایرانی جاافتاده ندارد و بومی‌سازی مزیت روشن می‌سازد (زبان فارسی، پرداخت/داده‌ی
محلی، یکپارچگی با سرویس‌های ایرانی)؛ کاربر دلیل واقعی برای انتخاب نسخه‌ی ایرانی دارد.
۵-۶: قابل ساخت است ولی مزیت نسخه‌ی ایرانی نسبت به خارجی کم یا نامطمئن است.
۳-۴: کاربر ایرانی همین نسخه‌ی خارجی را به‌راحتی استفاده می‌کند و دلیلی برای نسخه‌ی ایرانی
ندارد؛ مخصوصاً ابزار رایگان/متن‌باز جهانی بدون نیاز به بومی‌سازی (مثل ابزار ذخیره‌ی سایت‌ها که
متن‌باز است: iran حدود ۳ تا ۴)، یا نمونه‌ی جاافتاده‌ی ایرانی دارد.
۰-۲: وابسته به قانون/بانک/زیرساخت خارجی دست‌نیافتنی، یا محصول غول فناوری."""

def _screen_batch(batch):
    """Stage 1: one Gemini call screening a batch of ~25 products.

    Absolute rubric (same anchors as stage 2), generous keep threshold
    so a good Iran idea is not lost at screening. On any parse/API
    failure the WHOLE batch is kept (logged), never silently dropped.
    """
    if model is None:
        for p in batch:
            p["screen_idea"], p["screen_iran"] = 7, 6
        return batch
    listing = "\n".join(
        f"{i + 1}. {p['name']} | {p['tagline']} | "
        f"topics: {', '.join(p['topics'])} | votes: {p['votes']}"
        for i, p in enumerate(batch))
    prompt = f"""تو غربال‌گر کانال Peidano هستی. {len(batch)} محصول Product Hunt زیر را
فقط بر اساس معیار مطلق ثابت ارزیابی کن؛ نمره‌ی هر محصول مستقل از بقیه باشد،
نه مقایسه‌ای و نه بر اساس رتبه/رأی (رأی فقط اطلاعات زمینه است).

معیار idea: ۹-۱۰ ایده‌ی واقعاً نو و هیجان‌انگیز؛ ۷-۸ ایده‌ی خوب و متمایز؛
۵-۶ محصول معمولیِ تکراری؛ ۳-۴ ضعیف یا خیلی نیچ؛ ۰-۲ بی‌ارزش/اسپم.
{IRAN_RUBRIC}
مثال لنگر: ابزار AI نو برای کسب‌وکارهای کوچک که به داده/پرداخت محلی نیاز دارد و مشابه ایرانی ندارد ≈ 8/8؛
ابزار متن‌باز ذخیره‌ی سایت‌ها که ایرانی‌ها همین حالا استفاده می‌کنند ≈ iran 3 تا 4؛
اپ مدیریت کار معمولی ≈ 5/5؛ سرویس پرداخت آمریکایی ≈ iran 2.

محصول‌ها:
{listing}

فقط یک JSON array برگردان، برای هر محصول دقیقاً یک عضو با شماره‌ی خودش:
[{{"i": 1, "idea": عدد, "iran": عدد}}, ...]"""
    try:
        text = gemini_generate(prompt, temperature=0.1)
        m = re.search(r"\[.*\]", text, re.S)
        rows = json.loads(m.group(0))
        by_index = {int(r["i"]): r for r in rows}
        if len(by_index) != len(batch):
            raise ValueError(f"screen returned {len(by_index)}/{len(batch)} rows")
        for i, p in enumerate(batch):
            row = by_index[i + 1]
            p["screen_idea"] = float(row["idea"])
            p["screen_iran"] = float(row["iran"])
    except Exception as e:
        print(f"WARNING: batch screening failed ({e}); "
              f"keeping all {len(batch)} products in this batch")
        for p in batch:
            p["screen_idea"], p["screen_iran"] = SCREEN_MIN_IDEA, SCREEN_MIN_IRAN
    return batch


def screen_candidates(candidates, max_survivors=MAX_SURVIVORS):
    """Stage 1 over all candidates; returns (survivors, screened_out)."""
    screened = []
    for start in range(0, len(candidates), SCREEN_BATCH_SIZE):
        batch = candidates[start:start + SCREEN_BATCH_SIZE]
        screened.extend(_screen_batch(batch))
        print(f"  screened {min(start + SCREEN_BATCH_SIZE, len(candidates))}"
              f"/{len(candidates)}")
    survivors = [p for p in screened
                 if p["screen_idea"] >= SCREEN_MIN_IDEA
                 and p["screen_iran"] >= SCREEN_MIN_IRAN]
    screened_out = [p for p in screened if p not in survivors]
    survivors.sort(key=lambda p: (p["screen_idea"] + p["screen_iran"],
                                  p["votes"] or 0), reverse=True)
    if len(survivors) > max_survivors:
        print(f"WARNING: {len(survivors)} survivors; stage-2 cap "
              f"{max_survivors} applied, {len(survivors) - max_survivors} "
              f"held back: "
              + ", ".join(p["name"] for p in survivors[max_survivors:]))
        screened_out += survivors[max_survivors:]
        survivors = survivors[:max_survivors]
    print(f"stage1 screening: {len(candidates)} -> {len(survivors)} survivors "
          f"(keep idea>={SCREEN_MIN_IDEA}, iran>={SCREEN_MIN_IRAN})")
    return survivors, screened_out


def score_product(p):
    if model is None:
        return {"idea": 7, "iran": 6}
    prompt = f"""تو داور مستقل کانال Peidano هستی و فقط همین یک محصول را ارزیابی می‌کنی.
نام: {p['name']}
توضیح: {p['tagline']}
موضوع‌ها: {', '.join(p['topics'])}

مهم: نمره مطلق است، نه مقایسه‌ای. این محصول را با هیچ محصول دیگری مقایسه نکن؛
نمره باید دقیقاً بر اساس معیار ثابت زیر باشد، انگار تنها محصول دنیاست.

معیار idea (تازگی و جذابیت ایده):
۹-۱۰: ایده واقعاً نو و هیجان‌انگیز؛ دسته‌ی جدید می‌سازد یا مشکل مهمی را به روشی تازه حل می‌کند.
۷-۸: ایده‌ی خوب و متمایز؛ مشابه دارد ولی زاویه یا اجرای واضحاً بهتری دارد.
۵-۶: محصول معمولی؛ نسخه‌ی دیگری از چیزهای موجود، بدون تمایز روشن.
۳-۴: ایده‌ی ضعیف، خیلی نیچ یا تکراری.
۰-۲: بی‌ارزش، اسپم یا صرفاً تبلیغاتی.

{IRAN_RUBRIC}

مثال لنگر: یک ابزار AI نو که کار تکراری کسب‌وکارهای کوچک را خودکار می‌کند، به پرداخت/داده‌ی محلی نیاز دارد و در ایران مشابه ندارد ≈ idea 8, iran 8.
ابزار متن‌باز ذخیره‌ی سایت‌ها که کاربر ایرانی همین نسخه را استفاده می‌کند ≈ iran 3 تا 4، هرچقدر هم ساختش آسان باشد.
یک اپ مدیریت کار معمولی دیگر ≈ idea 5, iran 5. سرویس پرداخت آمریکایی ≈ iran 2.

فقط JSON برگردان: {{"idea": عدد, "iran": عدد}}"""
    try:
        text = gemini_generate(prompt, temperature=0.1)
        m = re.search(r"\{.*\}", text, re.S)
        data = json.loads(m.group(0))
        return {"idea": float(data["idea"]), "iran": float(data["iran"])}
    except Exception as e:
        # Scoring failure is NOT a rejection: return None so the caller
        # keeps the product out of history and it is retried next run.
        # (A run with an invalid Gemini key once wrote every candidate
        # to history as REJECTED with fallback 0/0 scores, poisoning it.)
        print(f"score failed for {p['name']}: {e}")
        return None



_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D"
    "\U0001F1E6-\U0001F1FF]+")


def strip_emojis(text):
    """Remove emojis so every explanatory paragraph starts with Persian
    text and stays right-aligned in Telegram (Soroush, 2026-12-24)."""
    cleaned = _EMOJI_RE.sub("", text)
    return "\n".join(line.strip() for line in cleaned.splitlines()).strip()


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
چرا جالب است: ۲ جمله.
فرصت در ایران: ۲ جمله درباره‌ی نسخه‌ی ایرانی و بازارش.
مانع اصلی: ۱ جمله.
فارسی روان، بدون هشتگ، بدون لینک و بدون هیچ ایموجی؛ هر بند توضیحی باید با متن فارسی شروع شود تا راست‌چین بماند. کل متن حداکثر ۹۰۰ کاراکتر باشد."""
        try:
            body = gemini_generate(prompt, temperature=0.4).strip()
        except Exception as e:
            print(f"write failed for {p['name']}: {e}")
            body = f"**{p['name']}**\n{p['tagline']}"
    month_label = ""
    if p.get("backfill_month"):
        month_label = f"\n\nمنتخب {p['backfill_month']} در Product Hunt"
    links = f"\n\n[Product Hunt]({p['url']})" if p["url"] else ""
    if p.get("website"):
        links += f" | [وب‌سایت]({p['website']})"
    return f"{strip_emojis(body)}{month_label}{links}\n@{CHANNEL_USERNAME}"


# ---------- daily Top-9 digest ----------
def _anchor_for(product, used):
    """Stable GitHub anchor id for a product (slug, else product id)."""
    base = re.sub(r"[^a-z0-9-]", "-",
                  (product.get("slug") or product["id"]).lower())
    base = re.sub(r"-+", "-", base).strip("-") or product["id"]
    anchor, n = base, 2
    while anchor in used:
        anchor = f"{base}-{n}"
        n += 1
    used.add(anchor)
    return anchor


def _digest_fallback(product):
    """Persian-starting fallback when Gemini is unavailable/fails."""
    tagline = strip_emojis(product.get("tagline") or "")
    one_line = f"توضیح رسمی محصول: {tagline}" if tagline else \
        "توضیحی برای این محصول ثبت نشده است."
    full = one_line
    return {"one_line": one_line, "full": full}


def digest_descriptions(top):
    """One batched Gemini call: one-line + full Persian text per product.

    Any failure falls back to the official tagline per product, so the
    digest still goes out. No emojis (strip_emojis), paragraphs start
    with Persian text for correct RTL rendering in Telegram.
    """
    if model is None:
        return [_digest_fallback(p) for p in top]
    listing = "\n".join(
        f"{i + 1}. {p['name']} | {p['tagline']} | "
        f"topics: {', '.join(p['topics'])} | votes: {p['votes']}"
        for i, p in enumerate(top))
    prompt = f"""تو سردبیر کانال فارسی Peidano هستی. برای هر یک از {len(top)} محصول برتر
Product Hunt زیر دو متن فارسی بنویس. فقط از اطلاعات ورودی استفاده کن؛ عدد یا
واقعیتی خارج از ورودی نساز و حدس قطعی نزن. هیچ ایموجی استفاده نکن و هر بند
توضیحی را با متن فارسی شروع کن.

برای هر محصول:
- one_line: یک جمله‌ی فارسی کوتاه که می‌گوید محصول چیست و چه مشکلی را حل می‌کند.
- full: توضیح کامل در سه بند با این شروع‌ها: «چرا جالب است:» و «فرصت در ایران:»
  و «مانع اصلی:». در بند فرصت در ایران سخت‌گیر باش: صرفاً قابل ساخت بودن کافی
  نیست؛ بگو آیا نسخه‌ی ایرانی در ایران نوآورانه است و کاربر دلیل واقعی دارد آن
  را به نسخه‌ی خارجی ترجیح دهد (نسخه‌ی خارجی در ایران قابل استفاده نیست یا
  محصول ذاتاً بومی‌سازی می‌خواهد)، یا برعکس کاربر همین نسخه‌ی خارجی، مخصوصاً
  اگر رایگان/متن‌باز باشد، را استفاده می‌کند و نسخه‌ی ایرانی مزیت ندارد.

محصول‌ها:
{listing}

فقط یک JSON array برگردان، برای هر محصول دقیقاً یک عضو با شماره‌ی خودش:
[{{"i": 1, "one_line": "...", "full": "..."}}, ...]"""
    try:
        text = gemini_generate(prompt, temperature=0.4)
        m = re.search(r"\[.*\]", text, re.S)
        rows = json.loads(m.group(0))
        by_index = {int(r["i"]): r for r in rows}
        if len(by_index) != len(top):
            raise ValueError(f"digest returned {len(by_index)}/{len(top)} rows")
        descriptions = []
        for i, p in enumerate(top):
            row = by_index[i + 1]
            one_line = " ".join(strip_emojis(str(row["one_line"])).split())
            full = strip_emojis(str(row["full"]))
            if not one_line or not full:
                raise ValueError(f"digest row {i + 1} empty")
            descriptions.append({"one_line": one_line, "full": full})
        return descriptions
    except Exception as e:
        print(f"WARNING: digest generation failed ({e}); "
              f"falling back to official taglines")
        return [_digest_fallback(p) for p in top]


def build_daily_markdown(date_str, top, descriptions, anchors):
    """daily/<date>.md content: full explanation per product + anchor."""
    parts = [f"# ۹ محصول برتر {date_str} در Product Hunt", ""]
    for i, (p, desc, anchor) in enumerate(
            zip(top, descriptions, anchors), start=1):
        parts.append(f'<a id="{anchor}"></a>')
        parts.append("")
        parts.append(f"## {i}. {p['name']}")
        parts.append("")
        if p.get("image"):
            parts.append("![" + p["name"] + "](" + p["image"] + ")")
            parts.append("")
        if p.get("votes") is not None:
            parts.append(f"رأی در Product Hunt: {p['votes']}")
            parts.append("")
        parts.append(desc["full"])
        parts.append("")
        links = []
        if p.get("url"):
            links.append(f"[Product Hunt]({p['url']})")
        if p.get("website"):
            links.append(f"[وب‌سایت]({p['website']})")
        if links:
            parts.append(" | ".join(links))
            parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def build_telegraph_nodes(product, desc):
    """Telegraph content nodes: image, Persian paragraphs, links."""
    nodes = []
    if product.get("image"):
        nodes.append({"tag": "img", "attrs": {"src": product["image"]}})
    nodes.append({"tag": "p", "children": [desc["one_line"]]})
    for para in desc["full"].split("\n\n"):
        para = strip_emojis(para.strip())
        if not para:
            continue
        lines = para.split("\n")
        if lines[0].strip() in EXPANDED_HEADINGS:
            nodes.append({"tag": "h3", "children": [lines[0].strip()]})
            rest = "\n".join(lines[1:]).strip()
            if rest:
                nodes.append({"tag": "p", "children": [rest]})
        else:
            nodes.append({"tag": "p", "children": [para]})
    if product.get("votes") is not None:
        nodes.append({"tag": "p", "children": [
            f"رأی در Product Hunt: {product['votes']}"]})
    link_children = []
    if product.get("url"):
        link_children.append({"tag": "a",
                              "attrs": {"href": product["url"]},
                              "children": ["Product Hunt"]})
    if product.get("website"):
        if link_children:
            link_children.append(" | ")
        link_children.append({"tag": "a",
                              "attrs": {"href": product["website"]},
                              "children": ["وب‌سایت"]})
    if link_children:
        nodes.append({"tag": "p", "children": link_children})
    nodes.append({"tag": "p", "children": [f"@{CHANNEL_USERNAME}"]})
    return nodes


_telegraph_token = None


def telegraph_token():
    """Env token, else create a fresh Peidano account (memory only)."""
    global _telegraph_token
    if TELEGRAPH_ACCESS_TOKEN:
        return TELEGRAPH_ACCESS_TOKEN
    if _telegraph_token:
        return _telegraph_token
    r = requests.post(f"{TELEGRAPH_API}/createAccount",
                      data={"short_name": "Peidano",
                            "author_name": "Peidano"}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegraph createAccount failed: {data.get('error')}")
    _telegraph_token = data["result"]["access_token"]  # never logged
    return _telegraph_token


EXPANDED_HEADINGS = [
    "این محصول چیست",
    "چطور کار می‌کند و امکانات اصلی",
    "مدل کسب‌وکار و مشتری هدف",
    "چرا جالب است",
    "فرصت در ایران",
    "مانع اصلی و ریسک‌ها",
    "جمع‌بندی",
]

# Per-run caches: a product in both selected posts and Top-9 digest
# gets ONE expanded explanation and ONE Telegraph page.
_expanded_cache = {}
_telegraph_page_cache = {}


def expanded_explanation(product, fallback_desc):
    """Dedicated long Persian explanation for the Telegraph page.

    One Gemini call per product (rate limiter applies), ~2500-4000
    chars across fixed sections. Grounded only in provided info; no
    invented numbers/facts. Any failure returns the short fallback
    text so the post/digest is never lost.
    """
    key = product["id"]
    if key in _expanded_cache:
        return _expanded_cache[key]
    result = None
    if model is not None:
        headings = "\n".join(EXPANDED_HEADINGS)
        prompt = f"""تو سردبیر کانال فارسی Peidano هستی؛ کانال ایده‌های محصولی دنیا برای اجرا در ایران.
برای صفحه‌ی تلگراف این محصول یک توضیح کامل و مفصل فارسی بنویس؛ این متن
محدودیت طول تلگرام را ندارد و باید خیلی کامل‌تر از یک پست کوتاه باشد
(حدود ۲۵۰۰ تا ۴۰۰۰ کاراکتر).

محصول: {product['name']}
توضیح رسمی: {product['tagline']}
موضوع‌ها: {', '.join(product.get('topics') or [])}
رأی در Product Hunt: {product.get('votes')}
وب‌سایت: {product.get('website') or 'ثبت نشده'}

قوانین:
- فقط از اطلاعات بالا استفاده کن؛ هیچ عدد، قیمت، آمار یا واقعیتی خارج از
  ورودی نساز. هرجا اطلاعات محدود است صریح بنویس «بر اساس اطلاعات موجود»
  و تحلیل را به‌عنوان برداشت محتمل ارائه کن، نه واقعیت قطعی.
- هیچ ایموجی استفاده نکن؛ هر بند با متن فارسی شروع شود.
- دقیقاً همین هفت عنوان را، هر کدام در یک خط جدا و بدون شماره و دونقطه،
  به همین ترتیب بیاور و زیر هر عنوان یک یا دو بند بنویس:
{headings}
- در بخش «فرصت در ایران» سخت‌گیر و مفصل باش: صرفاً قابل ساخت بودن کافی
  نیست؛ بررسی کن آیا نسخه‌ی ایرانی در ایران نوآورانه و بدون نمونه‌ی
  جاافتاده‌ی ایرانی است و کاربر دلیل واقعی دارد آن را به نسخه‌ی خارجی
  ترجیح دهد (نسخه‌ی خارجی در ایران قابل استفاده نیست: پرداخت، تحریم،
  زبان، داده‌ی محلی؛ یا محصول ذاتاً بومی‌سازی می‌خواهد: محتوای فارسی،
  مقررات ایران، سرویس محلی)، یا برعکس کاربر همین نسخه‌ی خارجی، مخصوصاً
  اگر رایگان/متن‌باز باشد، را استفاده می‌کند و نسخه‌ی ایرانی مزیت ندارد.
  اگر مزیت ایرانی روشن نیست، همین را صادقانه بگو."""
        try:
            text = strip_emojis(
                gemini_generate(prompt, temperature=0.4).strip())
            found = sum(1 for h in EXPANDED_HEADINGS if h in text)
            if found >= 5 and len(text) >= 800:
                result = text
            else:
                print(f"WARNING: expanded explanation for "
                      f"{product['name']} too thin "
                      f"({found} sections, {len(text)} chars); "
                      f"using short text on Telegraph page")
        except Exception as e:
            print(f"WARNING: expanded explanation failed for "
                  f"{product['name']}: {e}; using short text")
    if result is None:
        result = fallback_desc["full"]
    _expanded_cache[key] = result
    return result


def create_telegraph_page(product, desc):
    """Create one Telegraph page with the EXPANDED explanation.

    Cached per product id: selected ∩ Top-9 reuses the same page.
    Returns URL or None on failure (caller falls back gracefully).
    """
    if product["id"] in _telegraph_page_cache:
        return _telegraph_page_cache[product["id"]]
    desc = {"one_line": desc["one_line"],
            "full": expanded_explanation(product, desc)}
    try:
        r = requests.post(
            f"{TELEGRAPH_API}/createPage",
            data={"access_token": telegraph_token(),
                  "title": product["name"][:256],
                  "author_name": "Peidano",
                  "content": json.dumps(
                      build_telegraph_nodes(product, desc),
                      ensure_ascii=False),
                  "return_content": "false"},
            timeout=30)
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("error"))
        url = data["result"]["url"]
        _telegraph_page_cache[product["id"]] = url
        return url
    except Exception as e:
        print(f"WARNING: Telegraph page failed for {product['name']}: {e}")
        return None


def build_digest_message(date_str, top, descriptions, urls):
    """One Telegram message; each name links to its Telegraph page."""
    lines = ["۹ محصول برتر امروز در Product Hunt", ""]
    for i, (p, desc, url) in enumerate(
            zip(top, descriptions, urls), start=1):
        name = re.sub(r"([\[\]])", r"\\\1", p["name"])
        lines.append(f"{i}. [{name}]({url})" if url else f"{i}. {name}")
        lines.append(desc["one_line"])
        lines.append("")
    lines.append(f"@{CHANNEL_USERNAME}")
    return "\n".join(lines)


def prepare_digest(products, date_str, create_pages=True):
    """(relative_path, markdown, telegram_message) for the Top-9 digest.

    Digest names link to Telegraph pages; fallback is the Product Hunt
    URL (or the GitHub backup anchor). Dry-run creates no pages.
    """
    top = sorted(products, key=lambda p: p.get("votes") or 0,
                 reverse=True)[:DIGEST_TOP_N]
    descriptions = digest_descriptions(top)
    used = set()
    anchors = [_anchor_for(p, used) for p in top]
    markdown = build_daily_markdown(date_str, top, descriptions, anchors)
    urls = []
    for p, desc, anchor in zip(top, descriptions, anchors):
        url = None
        if create_pages:
            url = create_telegraph_page(p, desc)
            if url:
                print(f"telegraph: {p['name']} -> {url}")
        else:
            print(f"DRY RUN: would create Telegraph page for {p['name']}")
        urls.append(url or p.get("url") or
                    f"{REPO_BLOB_BASE}/daily/{date_str}.md#{anchor}")
        if create_pages and p["id"] in _expanded_cache:
            desc["full"] = _expanded_cache[p["id"]]
    if create_pages:
        markdown = build_daily_markdown(date_str, top, descriptions,
                                        anchors)
    message = build_digest_message(date_str, top, descriptions, urls)
    return f"daily/{date_str}.md", markdown, message


def _desc_from_post(product, post_text):
    """Derive Telegraph one-line/full text from a written selected post."""
    lines = []
    for line in post_text.splitlines():
        line = line.strip()
        if not line or line == f"**{product['name']}**":
            continue
        if line.startswith("[Product Hunt]") or line.startswith("@"):
            continue
        if line.startswith("منتخب "):
            continue
        lines.append(line)
    if not lines:
        return _digest_fallback(product)
    one_line = " ".join(lines[0].split())
    full = "\n\n".join(lines[1:]) or one_line
    return {"one_line": one_line, "full": full}


def selected_post(product, create_page=True):
    """Selected Iran post; English title links to its Telegraph page.

    Falls back to the plain bold-title post when Telegraph fails, so
    the post is never lost. Dry-run (create_page=False) creates nothing.
    """
    post = write_post(product)
    if f"**{product['name']}**" not in post:
        post = f"**{product['name']}**\n{post}"
    if not create_page:
        print(f"DRY RUN: would create Telegraph page for {product['name']}")
        return post
    url = create_telegraph_page(product, _desc_from_post(product, post))
    if not url:
        return post
    print(f"telegraph: {product['name']} -> {url}")
    name = re.sub(r"([\[\]])", r"\\\1", product["name"])
    return post.replace(f"**{product['name']}**", f"[{name}]({url})", 1)


# ---------- telegram ----------
TELEGRAM_TEXT_LIMIT = 4096


def split_telegram_text(text, limit=TELEGRAM_TEXT_LIMIT):
    """Split into <=limit chunks at paragraph/sentence boundaries.

    Never truncates: a long post becomes multiple messages, so no
    product is lost because of Telegram's character limit. Links at
    the end of the post stay intact in the final chunk.
    """
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for paragraph in text.split("\n\n"):
        pieces = [paragraph]
        while len(pieces[-1]) > limit:  # hard-split one huge paragraph
            cut = pieces[-1].rfind(". ", 0, limit)
            if cut < limit // 2:
                cut = pieces[-1].rfind(" ", 0, limit)
            if cut <= 0:
                cut = limit
            pieces = pieces[:-1] + [pieces[-1][:cut + 1], pieces[-1][cut + 1:].lstrip()]
        for piece in pieces:
            candidate = f"{current}\n\n{piece}" if current else piece
            if len(candidate) <= limit:
                current = candidate
            else:
                chunks.append(current)
                current = piece
    if current:
        chunks.append(current)
    return chunks


def _send_one(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for parse_mode in ("Markdown", None):
        payload = {"chat_id": CHANNEL_ID, "text": text}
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


def send_to_telegram(text):
    chunks = split_telegram_text(text)
    if len(chunks) > 1:
        print(f"post split into {len(chunks)} telegram messages "
              f"({len(text)} chars)")
    return all(_send_one(chunk) for chunk in chunks)


def select_products(scored, cap=MAX_POSTS_PER_DAY):
    """Every product above the absolute threshold, best first.

    Safety cap only prevents a channel flood on an exceptional day;
    anything cut by the cap is logged, never silently dropped.
    """
    accepted = [p for p in scored
                if p["idea"] >= MIN_IDEA_SCORE and p["iran"] >= MIN_IRAN_SCORE]
    accepted.sort(key=lambda p: (p["idea"] + p["iran"], p["votes"] or 0),
                  reverse=True)
    if len(accepted) > cap:
        print(f"WARNING: {len(accepted)} products above threshold; "
              f"safety cap {cap} applied, "
              f"{len(accepted) - cap} held back: "
              + ", ".join(p["name"] for p in accepted[cap:]))
    return accepted[:cap]


# ---------- main ----------
def main():
    if not GEMINI_API_KEY:
        raise SystemExit(
            "ERROR: PEIDANO_GEMINI_API_KEY is not set. Add the Gemini "
            "API key as a GitHub Actions secret named "
            "PEIDANO_GEMINI_API_KEY and pass it in the workflow env. "
            "Nothing was posted.")
    if not PH_API_TOKEN:
        raise SystemExit(
            "ERROR: PH_API_TOKEN is not set. Peidano is API-only "
            "(no RSS fallback); add the Product Hunt developer token "
            "as a GitHub Actions secret named PH_API_TOKEN. "
            "Nothing was posted.")
    backfill_year = None
    if PEIDANO_BACKFILL:
        try:
            backfill_year = int(PEIDANO_BACKFILL)
        except ValueError:
            raise SystemExit(
                f"ERROR: PEIDANO_BACKFILL={PEIDANO_BACKFILL!r} is not a "
                "year like 2026. Nothing was posted.")
    if PEIDANO_MODE not in ("all", "digest", "selected"):
        raise SystemExit(
            f"ERROR: PEIDANO_MODE={PEIDANO_MODE!r} must be all, digest "
            "or selected. Nothing was posted.")
    mode = "all" if backfill_year else PEIDANO_MODE
    print(f"mode={mode}" + (" (backfill ignores PEIDANO_MODE)"
                             if backfill_year and PEIDANO_MODE != "all" else ""))
    seen = load_history()
    try:
        products = (fetch_backfill(backfill_year) if backfill_year
                    else fetch_api())
    except Exception as e:
        raise SystemExit(
            f"ERROR: Product Hunt API failed ({e}). "
            "No fallback; nothing was posted.")
    print(f"source=api fetched={len(products)}")
    ph_date_str = (PEIDANO_DATE or
                   last_completed_ph_day_window()[0].date().isoformat())

    if mode == "digest":
        # Noon run: Top-9 only. No screening/scoring/selected posts and
        # NO history rows, so the 14:00 selected run sees every product.
        try:
            digest_path, markdown, digest_message = prepare_digest(
                products, ph_date_str, create_pages=not DRY_RUN)
        except Exception as e:
            raise SystemExit(f"ERROR: digest preparation failed ({e}). "
                             "Nothing was posted.")
        if DRY_RUN:
            print(f"DRY RUN DIGEST (would write {digest_path})")
            print(markdown); print(digest_message)
            print(f"done (dry run, digest): gemini_calls="
                  f"{GEMINI_LIMITER.call_count}")
            return
        os.makedirs(os.path.dirname(digest_path), exist_ok=True)
        with open(digest_path, "w", encoding="utf-8") as f:
            f.write(markdown)
        append_history([], extra_files=(digest_path,))
        ok = send_to_telegram(digest_message)
        print("sent: daily Top-9 digest" if ok else
              "WARNING: daily Top-9 digest send failed")
        print(f"done (digest): sent={1 if ok else 0} "
              f"gemini_calls={GEMINI_LIMITER.call_count}")
        return

    if backfill_year:
        # No lookback filter (old products on purpose); dedupe vs history
        # unless dry-running a test.
        candidates = (products if DRY_RUN else
                      [p for p in products if p["id"] not in seen])
    elif PEIDANO_DATE or DRY_RUN:
        candidates = products  # test mode: ignore history/lookback
    else:
        candidates = [p for p in products
                      if p["id"] not in seen and recent_enough(p)]
    print(f"new candidates={len(candidates)}")

    survivors, screened_out = screen_candidates(
        candidates,
        max_survivors=BACKFILL_MAX_SURVIVORS if backfill_year else MAX_SURVIVORS)

    scored, score_failed = [], []
    for p in survivors:
        s = score_product(p)
        if s is None:
            score_failed.append(p)
            print(f"  {p['name']}: SCORING FAILED (not rejected, "
                  f"not written to history; retried next run)")
            continue
        p.update(s)
        print(f"  {p['name']}: idea={s['idea']} iran={s['iran']} votes={p['votes']}")
        scored.append(p)  # rate limiter paces Gemini calls
    if score_failed:
        print(f"WARNING: scoring failed for {len(score_failed)} products "
              f"(Gemini/API error); they are NOT rejected and NOT in "
              f"history: " + ", ".join(p["name"] for p in score_failed))

    selected = select_products(
        scored, cap=BACKFILL_MAX_POSTS if backfill_year else MAX_POSTS_PER_DAY)
    rejected = screened_out + [p for p in scored if p not in selected]
    print(f"above threshold (idea>={MIN_IDEA_SCORE}, iran>={MIN_IRAN_SCORE}): "
          f"{len(selected)} selected, {len(rejected)} rejected/screened out")

    if DRY_RUN:
        print("DRY RUN: no Telegram send, no history write")
        for p in selected:
            print("\n----- DRY RUN POST -----")
            print(selected_post(p, create_page=False))
        if not backfill_year and mode != "selected":
            try:
                path, markdown, message = prepare_digest(
                    products, ph_date_str, create_pages=False)
                print(f"\n----- DRY RUN DIGEST (would write {path}) -----")
                print(markdown)
                print("----- DRY RUN DIGEST MESSAGE -----")
                print(message)
            except Exception as e:
                print(f"WARNING: digest preparation failed: {e}")
        print(f"\ndone (dry run): would send={len(selected)} "
              f"gemini_calls={GEMINI_LIMITER.call_count}")
        return

    rows = [("REJECTED", p["id"], p["name"]) for p in rejected]
    for p in selected:
        if send_to_telegram(selected_post(p)):
            rows.append(("SENT", p["id"], p["name"]))
            print(f"sent: {p['name']}")
        else:
            print(f"send failed, will retry next run: {p['name']}")
        time_module.sleep(3)
    # Daily Top-9 digest: prepared after the main posts so a digest
    # failure can never lose them; committed with history BEFORE the
    # digest message; digest names link to Telegraph pages.
    digest_path = digest_message = None
    if not backfill_year and mode != "selected":
        try:
            digest_path, markdown, digest_message = prepare_digest(
                products, ph_date_str)
            os.makedirs(os.path.dirname(digest_path), exist_ok=True)
            with open(digest_path, "w", encoding="utf-8") as f:
                f.write(markdown)
            print(f"digest written: {digest_path}")
        except Exception as e:
            print(f"WARNING: digest preparation failed ({e}); "
                  f"main posts are unaffected")
            digest_path = digest_message = None
    pushed = append_history(
        rows, extra_files=(digest_path,) if digest_path else ())
    if digest_message:
        if not pushed:
            print("WARNING: digest file push failed; links may not "
                  "resolve yet, sending digest anyway")
        try:
            if send_to_telegram(digest_message):
                print("sent: daily Top-9 digest")
            else:
                print("WARNING: daily Top-9 digest send failed")
        except Exception as e:
            print(f"WARNING: daily Top-9 digest send error: {e}")
    print(f"done: sent={sum(1 for r in rows if r[0]=='SENT')} "
          f"rejected={len(rejected)} score_failed={len(score_failed)} "
          f"gemini_calls={GEMINI_LIMITER.call_count}")


if __name__ == "__main__":
    main()
