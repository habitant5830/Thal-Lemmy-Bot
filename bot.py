import time
import calendar
import feedparser
import requests
import json
import os
import sys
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

DB_NAME = os.environ.get(
    "BOT_DATABASE",
    "lemmy_bot_test.db" if DRY_RUN else "lemmy_bot.db"
)

DB_PATH = Path(__file__).resolve().parent / DB_NAME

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

        connection.execute("""
            CREATE TABLE IF NOT EXISTS publication_attempts (
                canonical_url TEXT PRIMARY KEY,
                normalized_title TEXT NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL
                    CHECK(status IN (
                        'pending',
                        'posted',
                        'uncertain'
                    )),
                run_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
        """)

        # Add article_title to databases created by the earlier schema.
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(publication_attempts)"
            )
        }

        if "article_title" not in columns:
            connection.execute("""
                ALTER TABLE publication_attempts
                ADD COLUMN article_title TEXT NOT NULL DEFAULT ''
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
    """Check whether an article has already been processed or reserved."""

    canonical_url = normalize_url(url)

    with sqlite3.connect(DB_PATH, timeout=30) as connection:

        result = connection.execute("""
            SELECT 1
            FROM processed_articles
            WHERE canonical_url = ?

            UNION ALL

            SELECT 1
            FROM publication_attempts
            WHERE canonical_url = ?

            LIMIT 1
        """, (canonical_url, canonical_url)).fetchone()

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

def reserve_article(url, title, source, run_id):
    """Durably reserve an article before attempting publication."""

    canonical_url = normalize_url(url)
    normalized_title = normalize_title(title)
    now = int(time.time())

    with sqlite3.connect(DB_PATH, timeout=30) as connection:
        cursor = connection.execute("""
            INSERT OR IGNORE INTO publication_attempts (
                canonical_url,
                article_title,
                normalized_title,
                source,
                status,
                run_id,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
        """, (
            canonical_url,
            title,
            normalized_title,
            source,
            run_id,
            now,
            now
        ))

        return cursor.rowcount == 1


def get_pending_articles(run_id):
    """Retrieve pending articles reserved by this workflow run."""

    with sqlite3.connect(DB_PATH, timeout=30) as connection:
        connection.row_factory = sqlite3.Row

        rows = connection.execute("""
                        SELECT canonical_url, article_title, normalized_title, source
            FROM publication_attempts
            WHERE status = 'pending'
              AND run_id = ?
            ORDER BY created_at, canonical_url
        """, (run_id,)).fetchall()

    return [dict(row) for row in rows]


def update_publication_attempt(url, run_id, status):
    """Complete a pending attempt without allowing automatic retries."""

    if status not in ("posted", "uncertain"):
        raise ValueError("Invalid publication-attempt status")

    canonical_url = normalize_url(url)

    with sqlite3.connect(DB_PATH, timeout=30) as connection:
        cursor = connection.execute("""
            UPDATE publication_attempts
            SET status = ?, updated_at = ?
            WHERE canonical_url = ?
              AND run_id = ?
              AND status = 'pending'
        """, (
            status,
            int(time.time()),
            canonical_url,
            run_id
        ))

        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Could not update pending publication attempt: {canonical_url}"
            )

def complete_publication(url, title, run_id):
    """Atomically record a confirmed post and complete its attempt."""

    canonical_url = normalize_url(url)
    normalized_title = normalize_title(title)
    now = int(time.time())

    with sqlite3.connect(DB_PATH, timeout=30) as connection:

        cursor = connection.execute("""
            UPDATE publication_attempts
            SET status = 'posted', updated_at = ?
            WHERE canonical_url = ?
              AND run_id = ?
              AND status = 'pending'
        """, (now, canonical_url, run_id))

        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Could not complete publication: {canonical_url}"
            )

        connection.execute("""
            INSERT OR IGNORE INTO processed_articles (
                canonical_url,
                normalized_title,
                status,
                processed_at
            )
            VALUES (?, ?, 'posted', ?)
        """, (canonical_url, normalized_title, now))


def publish_reserved(run_id):
    """Publish only articles reserved by this particular run."""

    if DRY_RUN or not ALLOW_PUBLISH:
        raise RuntimeError(
            "Publishing blocked. Both DRY_RUN=false and "
            "ALLOW_PUBLISH=true are required."
        )

    posted_count = 0
    pending_articles = get_pending_articles(run_id)

    for article in pending_articles:

        url = article["canonical_url"]
        title = article["article_title"]
        source = article["source"]

        print(f"Attempting reserved article: {title}")

        if publish_article(title, url, source):

            complete_publication(url, title, run_id)
            posted_count += 1
            print(f"Confirmed and recorded: {title}")

        else:

            update_publication_attempt(url, run_id, "uncertain")
            print(
                f"Outcome uncertain; automatic retry prohibited: {title}"
            )

    print(f"Publication stage complete. Confirmed posts: {posted_count}")

    if posted_count >= 10:
        save_last_batch_time(time.time())
        print("Maximum batch reached. Two-hour cooldown activated.")

    return posted_count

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

    if response.status_code in (200, 201):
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

def reserve_feeds(max_articles_per_run, run_id):
    """Find eligible RSS articles and reserve them without publishing."""

    reserved_count = 0

    for feed_url in FEEDS:

        if reserved_count >= max_articles_per_run:
            break

        feed = fetch_feed(feed_url)

        if feed is None:
            continue

        for entry in feed.entries:

            if reserved_count >= max_articles_per_run:
                break

            link = getattr(entry, "link", None)

            if not link:
                continue

            title = getattr(entry, "title", "Untitled article")

            if should_skip_article(entry, link, title):
                continue

            source = feed.feed.get("title", "RSS Feed")

            if reserve_article(link, title, source, run_id):
                reserved_count += 1
                print(f"Reserved: {title}")

    print(f"Reservation complete. Total reserved: {reserved_count}")

    return reserved_count

def process_feeds(max_posts_per_run):
    """Process RSS feeds in dry-run mode only."""

    if not DRY_RUN:
        raise RuntimeError(
            "process_feeds() is disabled outside dry-run mode. "
            "Use the reserve and publish commands."
        )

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

    if len(sys.argv) == 1:
        if not DRY_RUN:
            raise SystemExit(
                "Production requires an explicit command: reserve or publish."
            )
        command = "dry-run"

    elif len(sys.argv) == 2 and sys.argv[1] in (
        "reserve", "publish", "dry-run"
    ):
        command = sys.argv[1]

    else:
        raise SystemExit(
            "Usage: python bot.py [dry-run|reserve|publish]"
        )

    if command == "dry-run" and not DRY_RUN:
        raise RuntimeError("Dry-run command requires DRY_RUN=true.")

    print("Starting Lemmy RSS bot...")
    print(f"[MODE] {'DRY RUN' if DRY_RUN else 'PRODUCTION'}")
    print(f"[DATABASE] {DB_PATH.name}")

    initialize_database()
    migrate_legacy_data()

    run_id = None

    if command in ("reserve", "publish"):
        run_id = os.environ.get("GITHUB_RUN_ID")

        if not run_id:
            raise RuntimeError(
                "GITHUB_RUN_ID is required for staged execution."
            )

    if command == "dry-run":

        if batch_cooldown_active():
            print("Batch cooldown active. Skipping this run.")
            return

        posted_count = process_feeds(10)

        print(
            f"Run complete. Total new posts made: {posted_count}"
        )

        if posted_count >= 10:
            save_last_batch_time(time.time())
            print("Maximum batch reached. Two-hour cooldown activated.")

    elif command == "reserve":

        if batch_cooldown_active():
            print("Batch cooldown active. No reservations made.")
            return

        reserved_count = reserve_feeds(10, run_id)

        print(
            f"Reservation stage complete. "
            f"Articles reserved: {reserved_count}"
        )

    elif command == "publish":

        publish_reserved(run_id)


if __name__ == "__main__":
    main()
