import feedparser

feeds = [
    ("CoinDesk",      "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("CoinTelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt",       "https://decrypt.co/feed"),
    ("TheBlock",      "https://www.theblock.co/rss.xml"),
]

for name, url in feeds:
    f = feedparser.parse(url)
    status  = f.get("status", "?")
    entries = len(f.entries)
    print(f"{name}: status={status}, entries={entries}")
    if entries > 0:
        print(f"  Первая новость: {f.entries[0].get('title', '?')}")
        print(f"  published_parsed: {f.entries[0].get('published_parsed', '?')}")
