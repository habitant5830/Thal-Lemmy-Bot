import time
import feedparser
import requests
import json
import os
from dotenv import load_dotenv

load_dotenv()

INSTANCE = os.environ.get("LEMMY_INSTANCE")
JWT_TOKEN = os.environ.get("JWT_TOKEN")
COMMUNITY_ID = int(os.environ.get("COMMUNITY_ID", 0))

# Curated, high-signal, human-driven Linux feeds
FEEDS = [
    "https://www.phoronix.com/rss.php",              # Deep kernel, hardware & benchmarks
    "https://lwn.net/headlines/newrss",              # Technical kernel and community analysis
    "https://www.gamingonlinux.com/article_rss.php", # Dedicated Linux gaming coverage
    "https://9to5linux.com/feed",                    # Reliable distro & desktop release tracker
    "https://archlinux.org/feeds/news/"              # Direct Arch Linux critical notices & updates
    "https://bits.debian.org/feeds/atom.xml"
]

# Promotional keywords collection
PROMOTIONAL_PHRASES = [
    "humble bundle",
    "steam sale",
    "discount code",
    "limited time offer",
    "save % on"
]

def is_promotional(title: str) -> bool:
    title_lower = title.lower()
    # Check if any strict promotional phrase exists in the title
    return any(phrase in title_lower for phrase in PROMOTIONAL_PHRASES)

def main():
    posted_count = 0
    MAX_POSTS_PER_RUN = 10

    # Load the expired list
    if os.path.exists("expired.json"):
        with open("expired.json", "r") as f:
            expired_links = json.load(f)
    else:
        expired_links = []

    # Load posted articles history from local file
    if os.path.exists("posted.json"):
        with open("posted.json", "r") as f:
            posted_links = json.load(f)
    else:
        posted_links = []

    COOLDOWN_SECONDS = 2 * 60 * 60  # 3 hours in seconds

    # Check if a previous run happened within the cooldown window
    if os.path.exists("last_run.json"):
        with open("last_run.json", "r") as f:
            data = json.load(f)
            last_run = data.get("time", 0)
            elapsed = time.time() - last_run
            
            if elapsed < COOLDOWN_SECONDS:
                remaining_mins = int((COOLDOWN_SECONDS - elapsed) / 60)
                print(f"Max post limit exceeded! Cooldown active. Be patiet and Try again in {remaining_mins} minutes.")
                return

    for feed_url in FEEDS:
        feed = feedparser.parse(feed_url)
        for entry in feed.entries[:3]: 
            if posted_count >= MAX_POSTS_PER_RUN:
                break

            # Skip if already processed in previous runs
            if entry.link in posted_links or entry.link in expired_links:
                print(f"Skipping (already processed): {entry.title}")
                continue
            
            # Skip promotional blogs
            title = entry.get("title", "")

            if is_promotional(title):
                print(f"Skipping promotional post: {title}")
                continue  # Skip to the next article

            # Skip paywalled items or weekly roundups
            if "[$]" in entry.title or "Weekly Edition" in entry.title:
                print(f"Skipping weekly/subscription post: {entry.title}")
                expired_links.append(entry.link)
                with open("expired.json", "w") as f:
                    json.dump(expired_links, f)
                continue

            # Check age: Skip and save to expired.json if older than 24 hours (86400 seconds)
            if hasattr(entry, "published_parsed") and entry.published_parsed:
                article_time = time.mktime(entry.published_parsed)
                current_time = time.time()
                
                if (current_time - article_time) > 86400:
                    print(f"Skipping old news (>24h): {entry.title}")
                    expired_links.append(entry.link)
                    with open("expired.json", "w") as f:
                        json.dump(expired_links, f)
                    continue
            
            print(f"Attempting to post: {entry.title}")
            
            post_data = {
                "community_id": COMMUNITY_ID,
                "name": entry.title,
                "url": entry.link,
                "body": f"Source: {feed.feed.get('title', 'RSS Feed')}"
            }
            
            headers = {"Authorization": f"Bearer {JWT_TOKEN}"}
            post_data["auth"] = JWT_TOKEN

            response = requests.post(f"{INSTANCE}/api/v3/post", json=post_data, headers=headers)
            
            if response.status_code == 200:
                print("Successfully posted!")
                posted_count += 1
                posted_links.append(entry.link)
                with open("posted.json", "w") as f:
                    json.dump(posted_links, f)
            else:
                print(f"Failed to post: {response.text}")

    print(f"Run complete. Total new posts made: {posted_count}")
    
    if posted_count>=MAX_POSTS_PER_RUN:
        with open("last_run.json", "w") as f:
            json.dump({"time": time.time()},f)
    else:
        if os.path.exists("last_run.json"):
            os.remove("last_run.json")

if __name__ == "__main__":
    main()