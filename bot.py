import time
import calendar
import feedparser
import requests
import json
import os
import sqlite3
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from dotenv import load_dotenv

load_dotenv()

INSTANCE = os.environ.get("LEMMY_INSTANCE")
JWT_TOKEN = os.environ.get("JWT_TOKEN")
COMMUNITY_ID = int(os.environ.get("COMMUNITY_ID", 0))

# Publishing safety controls
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"

ALLOW_PUBLISH = os.environ.get(
    "ALLOW_PUBLISH", "false"
).lower() == "true"

DB_PATH = Path(__file__).resolve().parent / (
    "lemmy_bot_test.db" if DRY_RUN else "lemmy_bot.db"
)

# Configuration validation
if not INSTANCE:
    raise ValueError("LEMMY_INSTANCE is missing from .env")

if not JWT_TOKEN:
    raise ValueError("JWT_TOKEN is missing from .env")

if COMMUNITY_ID <= 0:
    raise ValueError("COMMUNITY_ID must be a positive integer")

if not INSTANCE.startswith(("https://", "http://")):
    raise ValueError("LEMMY_INSTANCE must be a valid HTTP or HTTPS URL")

# Curated, high-signal, human-driven Linux feeds
FEEDS = [
    "https://www.phoronix.com/rss.php",              
    "https://lwn.net/headlines/newrss",              
    "https://www.gamingonlinux.com/article_rss.php", 
    "https://fedoramagazine.org/feed/",
    "https://www.omgubuntu.co.uk/feed",                   
    "https://archlinux.org/feeds/news/",             
    "https://bits.debian.org/feeds/atom.xml"
]

def initialize_database():
    """Create the SQLite database and required tables."""

    with sqlite3.connect(DB_PATH, timeout=30) as connection:

        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")

        connection.execute("""
            CREATE TABLE IF NOT EXISTS processed_articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_url TEXT NOT NULL UNIQUE,
                normalized_title TEXT NOT NULL,
                status TEXT NOT NULL
                    CHECK(status IN ('posted', 'expired')),
                processed_at INTEGER NOT NULL
            )
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_article_title
            ON processed_articles(normalized_title)
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        connection.commit()

def normalize_url(url):
    """Normalize an article URL for duplicate detection."""

    parts = urlsplit(url.strip())

    tracking_parameters = {
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
    }

    query_parameters = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in tracking_parameters
        and not key.lower().startswith("utm_")
    ]

    return urlunsplit((
        parts.scheme.lower(),
        parts.netloc.lower(),
        parts.path.rstrip("/") or "/",
        urlencode(sorted(query_parameters)),
        ""
    ))

def normalize_title(title):
    """Normalize an article title for duplicate detection."""

    title = unicodedata.normalize("NFKC", title)
    title = title.casefold()
    title = re.sub(r"[^\w]+", " ", title)

    return " ".join(title.split())

def article_exists(url):
    """Check whether an article has already been processed."""

    canonical_url = normalize_url(url)

    with sqlite3.connect(DB_PATH, timeout=30) as connection:

        result = connection.execute("""
            SELECT 1
            FROM processed_articles
            WHERE canonical_url = ?
            LIMIT 1
        """, (canonical_url,)).fetchone()

    return result is not None

def record_article(url, title, status):
    """Store a processed article in SQLite."""

    if status not in ("posted", "expired"):
        raise ValueError("Invalid article status")

    canonical_url = normalize_url(url)
    normalized_title = normalize_title(title)

    with sqlite3.connect(DB_PATH, timeout=30) as connection:

        connection.execute("""
            INSERT OR IGNORE INTO processed_articles (
                canonical_url,
                normalized_title,
                status,
                processed_at
            )
            VALUES (?, ?, ?, ?)
        """, (
            canonical_url,
            normalized_title,
            status,
            int(time.time())
        ))

def get_last_batch_time():
    """Read the timestamp of the last completed 10-post batch."""

    with sqlite3.connect(DB_PATH, timeout=30) as connection:

        result = connection.execute("""
            SELECT value
            FROM bot_state
            WHERE key = ?
        """, ("last_batch_time",)).fetchone()

    if result is None:
        return None

    try:
        return float(result[0])
    except (TypeError, ValueError) as error:
        raise RuntimeError(
            "The SQLite batch cooldown timestamp is invalid."
        ) from error

def save_last_batch_time(timestamp):
    """Store the timestamp of the last completed 10-post batch."""

    with sqlite3.connect(DB_PATH, timeout=30) as connection:

        connection.execute("""
            INSERT INTO bot_state (key, value)
            VALUES (?, ?)
            ON CONFLICT(key)
            DO UPDATE SET value = excluded.value
        """, ("last_batch_time", str(timestamp)))

        connection.commit()


def batch_cooldown_active():
    """Check whether the two-hour batch cooldown is active."""

    COOLDOWN_SECONDS = 2 * 60 * 60

    last_run = get_last_batch_time()

    if last_run is None:
        return False

    elapsed = time.time() - last_run

    if elapsed < COOLDOWN_SECONDS:
        remaining_mins = int(
            (COOLDOWN_SECONDS - elapsed) / 60
        )

        print(
            f"Batch cooldown active. "
            f"Try again in {remaining_mins} minutes."
        )

        return True

    return False

def fetch_feed(feed_url):
    """Fetch and parse an RSS feed safely."""

    try:
        response = requests.get(feed_url, timeout=(10, 30))
        response.raise_for_status()

        feed = feedparser.parse(response.content)

        if getattr(feed, "bozo", False):
            print(
                f"Invalid or malformed feed {feed_url}: "
                f"{feed.bozo_exception}"
            )
            return None

        return feed

    except requests.RequestException as error:
        print(f"Failed to reach feed {feed_url}: {error}")
        return None

    except Exception as error:
        print(f"Failed to parse feed {feed_url}: {error}")
        return None

def should_skip_article(entry, link, title):
    """Determine whether an RSS article should be skipped."""

    if article_exists(link):
        print(f"Skipping (already processed): {title}")
        return True

    # Skip paywalled items or weekly roundups.
    if "[$]" in title or "Weekly Edition" in title:
        print(f"Skipping weekly/subscription post: {title}")
        record_article(link, title, "expired")
        return True

    # Skip articles older than 24 hours.
    if hasattr(entry, "published_parsed") and entry.published_parsed:
        article_time = calendar.timegm(entry.published_parsed)
        current_time = time.time()

        if (current_time - article_time) > 86400:
            print(f"Skipping old news (>24h): {title}")
            record_article(link, title, "expired")
            return True

    return False


def publish_article(title, link, source):
    """Submit an article to the Lemmy community."""

    if DRY_RUN:
        print(f"[DRY RUN] Would publish: {title}")
        return False

    if not ALLOW_PUBLISH:
        raise RuntimeError(
            "Publishing blocked: ALLOW_PUBLISH is not enabled."
        )

    post_data = {
        "community_id": COMMUNITY_ID,
        "name": title,
        "url": link,
        "body": f"Source: {source}"
    }

    headers = {
        "Authorization": f"Bearer {JWT_TOKEN}"
    }

    try:
        response = requests.post(
            f"{INSTANCE}/api/v3/post",
            json=post_data,
            headers=headers,
            timeout=15
        )
    except requests.RequestException as error:
        print(f"Failed to reach Lemmy: {error}")
        return False

    if response.status_code == 200:
        print("Successfully posted!")
        return True

    print(f"Failed to post: {response.text}")
    return False


def migrate_legacy_data():
    """Import existing JSON history into SQLite without deleting it."""

    base_dir = Path(__file__).resolve().parent

    posted_file = base_dir / "posted.json"
    expired_file = base_dir / "expired.json"
    last_run_file = base_dir / "last_run.json"

    with sqlite3.connect(DB_PATH, timeout=30) as connection:

        # Import previously posted articles first.
        for filename, status in (
            (posted_file, "posted"),
            (expired_file, "expired"),
        ):

            if not filename.exists():
                continue

            try:
                with open(filename, "r", encoding="utf-8") as file:
                    articles = json.load(file)

            except (json.JSONDecodeError, OSError) as error:
                raise RuntimeError(
                    f"Cannot migrate {filename.name}: {error}"
                ) from error

            if not isinstance(articles, list):
                raise RuntimeError(
                    f"{filename.name} must contain a JSON list."
                )

            for url in articles:

                if not isinstance(url, str) or not url.strip():
                    continue

                canonical_url = normalize_url(url)

                connection.execute("""
                    INSERT OR IGNORE INTO processed_articles (
                        canonical_url,
                        normalized_title,
                        status,
                        processed_at
                    )
                    VALUES (?, ?, ?, ?)
                """, (
                    canonical_url,
                    f"legacy:{canonical_url}",
                    status,
                    int(time.time())
                ))

        # Import the previous batch cooldown timestamp.
        if last_run_file.exists():

            try:
                with open(last_run_file, "r", encoding="utf-8") as file:
                    data = json.load(file)

            except (json.JSONDecodeError, OSError) as error:
                raise RuntimeError(
                    f"Cannot migrate last_run.json: {error}"
                ) from error

            if not isinstance(data, dict):
                raise RuntimeError(
                    "last_run.json must contain a JSON object."
                )

            last_run = data.get("time")

            if isinstance(last_run, (int, float)) and not isinstance(last_run, bool):
                connection.execute("""
                    INSERT OR IGNORE INTO bot_state (key, value)
                    VALUES (?, ?)
                """, ("last_batch_time", str(last_run)))

    print("Legacy JSON migration completed.")


def process_feeds(max_posts_per_run):
    """Process RSS feeds and publish eligible articles."""

    posted_count = 0

    for feed_url in FEEDS:

        if posted_count >= max_posts_per_run:
            break

        feed = fetch_feed(feed_url)

        if feed is None:
            continue

        for entry in feed.entries:

            link = getattr(entry, "link", None)

            if not link:
                continue

            if posted_count >= max_posts_per_run:
                break

            title = getattr(entry, "title", "Untitled article")

            if should_skip_article(entry, link, title):
                continue

            print(f"Attempting to post: {title}")

            source = feed.feed.get("title", "RSS Feed")

            if publish_article(title, link, source):
                posted_count += 1
                record_article(link, title, "posted")

    return posted_count


def main():

    # Prevent accidental production execution
    if not DRY_RUN and not ALLOW_PUBLISH:
        raise RuntimeError(
            "Production execution blocked. "
            "Set ALLOW_PUBLISH=true to authorize publishing."
        )

    print("Starting Lemmy RSS bot...")

    if DRY_RUN:
        print("[MODE] DRY RUN - No posts will be submitted.")
    else:
        print("[MODE] PRODUCTION - Publishing is enabled.")

    print(f"[DATABASE] {DB_PATH.name}")

    initialize_database()
    migrate_legacy_data()

    MAX_POSTS_PER_RUN = 10

    if batch_cooldown_active():
        return

    posted_count = process_feeds(MAX_POSTS_PER_RUN)

    print(f"Run complete. Total new posts made: {posted_count}")

    # Activate cooldown only after 10 successful posts.
    if posted_count >= MAX_POSTS_PER_RUN:
        save_last_batch_time(time.time())
        print("Maximum batch reached. Two-hour cooldown activated.")


if __name__ == "__main__":
    main()
