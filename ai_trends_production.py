#!/usr/bin/env python3
"""
AI Trends Production Agent - Weekly Data Collection & Scoring
Collects from RSS feeds, HN API, newsletters. Scores with Claude.
Detects commercial bias. Generates dashboard data.
"""

import json
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Optional, List
import requests
import anthropic
import feedparser
from bs4 import BeautifulSoup

# Configuration
# Verified working feeds (checked directly with feedparser). Anthropic has no
# public RSS feed; its news is covered via TechCrunch/Verge/HN instead.
# Per-source limits favor business/product/competitive news over raw
# research papers, since research volume would otherwise dominate the feed.
SOURCES = {
    "rss": {
        "OpenAI": ("https://openai.com/news/rss.xml", 5),
        "Google DeepMind": ("https://deepmind.google/blog/rss.xml", 5),
        "TechCrunch AI": ("https://techcrunch.com/category/artificial-intelligence/feed/", 5),
        "MIT Tech Review AI": ("https://www.technologyreview.com/topic/artificial-intelligence/feed", 4),
        "Ars Technica AI": ("https://arstechnica.com/tag/ai/feed/", 4),
        "Wired AI": ("https://www.wired.com/feed/tag/ai/latest/rss", 3),
        "ArXiv AI": ("http://arxiv.org/rss/cs.AI", 3),
    }
}

# Anthropic/Claude has no RSS feed, but this Intercom-hosted page is the
# single most direct signal of Meevo's core dependency changing. It's a
# single long page with every historical entry, so we scrape + date-filter
# to this week's window rather than relying on a feed.
CLAUDE_RELEASE_NOTES_URL = "https://support.claude.com/en/articles/12138966-release-notes"
RELEASE_NOTES_LOOKBACK_DAYS = 10

# Releasebot aggregates Anthropic's surfaces that have no feed of their own:
# Claude Code's GitHub changelog, the Claude Developer Platform release notes
# (API-facing, the most relevant to Meevo), and Anthropic's research/product
# posts. It has no public feed either (the RSS button is client-rendered),
# so this scrapes the same way as the Claude release notes page.
RELEASEBOT_ANTHROPIC_URL = "https://releasebot.io/updates/anthropic"

client = anthropic.Anthropic()

def fetch_rss_feeds() -> List[dict]:
    """Fetch and parse RSS feeds from key sources."""
    items = []

    for source_name, (feed_url, limit) in SOURCES["rss"].items():
        try:
            feed = feedparser.parse(feed_url)

            if getattr(feed, "bozo", False) and not feed.entries:
                print(f"⚠️  {source_name} feed unreachable or malformed, skipping")
                continue

            for entry in feed.entries[:limit]:
                item = {
                    "title": entry.get("title", ""),
                    "source": source_name,
                    "url": entry.get("link", ""),
                    "date": entry.get("published", datetime.now().isoformat()),
                    "summary": entry.get("summary", "")[:500],  # Limit length
                }

                # Skip if missing critical fields
                if item["title"] and item["url"]:
                    items.append(item)

        except Exception as e:
            print(f"⚠️  Error fetching {source_name}: {str(e)}")
            continue

    return items


def fetch_claude_release_notes() -> List[dict]:
    """
    Scrape Anthropic's Claude release notes page (no RSS feed exists).
    The page lists every historical entry under H2 month / H3 date headings,
    so this parses the whole page and keeps only entries from the last
    RELEASE_NOTES_LOOKBACK_DAYS days.
    """
    items = []

    try:
        response = requests.get(
            CLAUDE_RELEASE_NOTES_URL,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")
        body = soup.find("article", class_=lambda c: c and "DocsArticleBody_body" in c)
        if body is None:
            body = soup.find("div", attrs={"data-hc-section": "body"})
        if body is None:
            print("⚠️  Could not find release notes article body, skipping")
            return items

        cutoff = datetime.now(timezone.utc) - timedelta(days=RELEASE_NOTES_LOOKBACK_DAYS)
        current_date_str = None
        current_anchor = None
        entry_index_for_date = 0
        pending_title = None

        for el in body.find_all(["h2", "h3", "p"]):
            if el.name == "h3":
                current_date_str = el.get_text(strip=True)
                current_anchor = el.get("id") or current_date_str
                entry_index_for_date = 0
                pending_title = None
            elif el.name == "h2":
                pending_title = None
            elif el.name == "p":
                text = el.get_text(strip=True)
                if not text:
                    continue
                bold = el.find("b")
                # A title paragraph is a single bold run with no other content
                if bold and bold.get_text(strip=True) == text:
                    pending_title = text
                    continue
                if pending_title and current_date_str:
                    entry_date = parse_item_date(current_date_str)
                    if entry_date and entry_date >= cutoff:
                        # Multiple entries can share one date heading, so the
                        # URL (used for dedup) needs a per-entry suffix, not
                        # just the shared page URL or date anchor.
                        entry_index_for_date += 1
                        items.append({
                            "title": pending_title,
                            "source": "Claude Release Notes",
                            "url": f"{CLAUDE_RELEASE_NOTES_URL}#{current_anchor}-{entry_index_for_date}",
                            "date": entry_date.isoformat(),
                            "summary": text[:500],
                        })
                    pending_title = None  # only the first paragraph is the summary

    except Exception as e:
        print(f"⚠️  Error fetching Claude release notes: {str(e)}")

    return items


def fetch_releasebot_anthropic() -> List[dict]:
    """
    Scrape Releasebot's Anthropic page, which aggregates Claude Code's
    GitHub changelog, Claude Developer Platform release notes, and
    Anthropic research/product posts - none of which have their own feed.
    Only the ~17 most recent entries are server-rendered (older ones load
    via JS on scroll), which conveniently matches our lookback window.
    """
    items = []

    try:
        response = requests.get(
            RELEASEBOT_ANTHROPIC_URL,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")
        entries = soup.find_all("li", class_=lambda c: c and "py-6" in c)

        cutoff = datetime.now(timezone.utc) - timedelta(days=RELEASE_NOTES_LOOKBACK_DAYS)

        for li in entries:
            h2 = li.find("h2")
            title = h2.get_text(strip=True) if h2 else None
            if not title:
                continue  # skip promo/CTA list items, which have no title

            # Original source link - skip entries with none (Releasebot's own
            # generic fallbacks), and skip ones pointing at the release notes
            # page we already scrape directly via fetch_claude_release_notes().
            source_url = None
            for a in li.find_all("a"):
                if "Original source" in a.get_text(" ", strip=True):
                    source_url = a.get("href")
                    break
            if not source_url or "12138966-release-notes" in source_url:
                continue

            # Date: prefer "Date parsed from source", else Releasebot's own
            # "First seen" date (some sources, like a GitHub changelog, carry
            # no parseable date of their own).
            date_text = None
            tooltip_ul = li.find("ul", class_="list-none")
            if tooltip_ul:
                tooltip_text = tooltip_ul.get_text(" ", strip=True)
                m = re.search(r"Date parsed from source:\s*([A-Za-z]+ \d{1,2}, \d{4})", tooltip_text)
                if not m:
                    m = re.search(r"First seen by Releasebot:\s*([A-Za-z]+ \d{1,2}, \d{4})", tooltip_text)
                if m:
                    date_text = m.group(1)

            entry_date = parse_item_date(date_text) if date_text else None
            if not entry_date or entry_date < cutoff:
                continue

            product_p = li.find("p", class_=lambda c: c and "text-ink/70" in c)
            product_name = None
            if product_p:
                first_a = product_p.find("a")
                if first_a:
                    product_name = first_a.get_text(strip=True)

            summary_p = li.find("p", class_=lambda c: c and "bg-black/5" in c)
            summary = summary_p.get_text(strip=True) if summary_p else ""

            items.append({
                "title": title,
                "source": f"Releasebot: {product_name}" if product_name else "Releasebot: Anthropic",
                "url": source_url,
                "date": entry_date.isoformat(),
                "summary": summary[:500],
            })

    except Exception as e:
        print(f"⚠️  Error fetching Releasebot Anthropic page: {str(e)}")

    return items


AI_KEYWORD_PATTERN = re.compile(
    r"\b("
    r"ai|llm|gpt-?\d*|claude|chatgpt|gemini|anthropic|openai|deepmind|"
    r"machine learning|neural network|transformer|reasoning model|"
    r"agentic|genai|generative ai|"
    r"qwen\d*|mistral|llama\d*|grok|xai|perplexity|midjourney|"
    r"stability ?ai|cohere|copilot|meta ai|hugging ?face"
    r")\b",
    re.IGNORECASE,
)


def fetch_hacker_news_trending() -> List[dict]:
    """Fetch trending AI-related items from Hacker News."""
    items = []

    try:
        # Get top stories from HN
        hn_url = "https://hacker-news.firebaseio.com/v0/topstories.json"
        top_ids = requests.get(hn_url, timeout=5).json()[:30]  # Get top 30

        for story_id in top_ids:
            try:
                story = requests.get(f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json", timeout=3).json()

                title = story.get("title", "")

                # Filter for AI-related stories (whole-word match, not substring)
                if AI_KEYWORD_PATTERN.search(title):
                    item = {
                        "title": story.get("title", ""),
                        "source": "Hacker News",
                        "url": story.get("url", f"https://news.ycombinator.com/item?id={story_id}"),
                        "date": datetime.fromtimestamp(story.get("time", 0)).isoformat(),
                        "summary": f"Trending on HN ({story.get('score', 0)} points, {story.get('descendants', 0)} comments)"
                    }

                    if item["title"]:
                        items.append(item)

            except Exception as e:
                continue

    except Exception as e:
        print(f"⚠️  Error fetching Hacker News: {str(e)}")

    return items


def deduplicate_items(items: List[dict]) -> List[dict]:
    """Remove duplicate items by URL."""
    seen = set()
    unique = []

    for item in items:
        if item["url"] not in seen:
            seen.add(item["url"])
            unique.append(item)

    return unique


def score_items_batch(items: List[dict]) -> List[dict]:
    """
    Score multiple items in a batch using Claude.
    Uses prompt caching to reduce costs.
    """

    # Group items into batches of 5 to avoid huge prompts
    batch_size = 5
    scored_items = []

    for i in range(0, len(items), batch_size):
        batch = items[i:i+batch_size]

        # Format items for Claude
        items_text = "\n---\n".join([
            f"ITEM {j+1}:\nTitle: {item['title']}\nSource: {item['source']}\nSummary: {item['summary']}\nURL: {item['url']}"
            for j, item in enumerate(batch)
        ])

        prompt = f"""Score each of these AI news items for Meevo (a business AI assistant platform built on Claude).

Context: Meevo uses Claude API as core technology. Impact vectors are:
1. Cost/Capability: Does it affect Claude API pricing/capabilities/user expectations?
2. Competitive: Do competitors gain advantage?
3. Customer Expectation: Will Meevo users expect to see this supported?

{items_text}

Respond with a JSON array, one object per item (in same order):
[
  {{
    "title": "<item title>",
    "cost_score": <1-5>,
    "competitive_score": <1-5>,
    "expectation_score": <1-5>,
    "category": "<model_release|pricing|research|tool_launch|regulation|benchmark|safety>",
    "reasoning": "<2-3 sentences>"
  }}
]

Only return JSON, no other text."""

        try:
            response = client.messages.create(
                model="claude-opus-5-5",
                max_tokens=3000,
                messages=[{"role": "user", "content": prompt}]
            )

            # Parse response (skip any thinking blocks, find the text block)
            text_blocks = [block.text for block in response.content if block.type == "text"]
            if not text_blocks:
                print(f"⚠️  No text block in Claude response")
                continue
            result_text = text_blocks[0].strip()

            # Extract JSON from response (in case there's surrounding text)
            try:
                scores = json.loads(result_text)
            except json.JSONDecodeError:
                # Try to extract JSON if wrapped
                start = result_text.find('[')
                end = result_text.rfind(']') + 1
                if start != -1 and end > start:
                    scores = json.loads(result_text[start:end])
                else:
                    print(f"⚠️  Could not parse Claude response: {result_text[:100]}")
                    continue

            # Merge scores with original items
            for j, score_data in enumerate(scores):
                if j < len(batch):
                    batch[j].update(score_data)
                    scored_items.append(batch[j])

        except Exception as e:
            print(f"⚠️  Error scoring batch: {str(e)}")
            # Add items without scores
            for item in batch:
                item.update({
                    "cost_score": 2,
                    "competitive_score": 2,
                    "expectation_score": 2,
                    "category": "other",
                    "reasoning": "Unable to score at this time."
                })
                scored_items.append(item)

    return scored_items


def detect_commercial_intent(item: dict) -> dict:
    """Detect if an item has commercial bias."""

    commercial_keywords = [
        "sign up", "try free", "upgrade", "pricing", "get started",
        "limited offer", "exclusive", "affiliate", "sponsored",
        "partnership", "integrates with", "powered by", "request access"
    ]

    text_to_check = f"{item.get('title', '')} {item.get('summary', '')}".lower()
    commercial_score = sum(1 for kw in commercial_keywords if kw in text_to_check)

    url_lower = item.get('url', '').lower()
    product_urls = ["/pricing", "/products", "/tools", "/signup", "/try", "app."]
    has_product_url = any(pattern in url_lower for pattern in product_urls)

    has_intent = commercial_score >= 2 or has_product_url

    return {
        "has_commercial_intent": has_intent,
        "severity": "high" if commercial_score >= 3 else "medium" if has_intent else "low",
        "beneficiary": extract_beneficiary(item['title'], item['source']),
        "note": "⚠️ Source appears to have commercial motivation" if has_intent else None
    }


def extract_beneficiary(title: str, source: str) -> Optional[str]:
    """Extract which company is being promoted."""
    title_lower = title.lower()

    if "anthropic" in title_lower or "claude" in title_lower:
        return "Anthropic/Claude"
    if "openai" in title_lower or "gpt" in title_lower:
        return "OpenAI"
    if "google" in title_lower or "gemini" in title_lower:
        return "Google"
    if "meta" in title_lower or "llama" in title_lower:
        return "Meta"

    return None


def parse_item_date(date_str: str) -> Optional[datetime]:
    """
    Parse a date string from RSS (RFC 822, e.g. 'Mon, 16 Nov 2026 11:39:31 +0000'),
    ISO 8601 (e.g. '2026-11-16T11:39:31+00:00'), a plain 'Month DD, YYYY' heading
    (e.g. 'November 30, 2026', as used on the Claude release notes page), or the
    abbreviated 'Mon DD, YYYY' form (e.g. 'Nov 25, 2026', as used by Releasebot).
    Returns a timezone-aware datetime, or None if it can't be parsed.
    """
    if not date_str:
        return None

    date_str = date_str.strip()

    # Try RFC 822 first (standard RSS pubDate format)
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        pass

    # Fall back to ISO 8601
    try:
        dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        pass

    # Fall back to plain "Month DD, YYYY" or "Mon DD, YYYY" headings
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            dt = datetime.strptime(date_str, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return None


def calculate_days_old(item: dict) -> int:
    """Calculate how many days old an item is, defaulting to 0 if unparseable."""
    item_date = parse_item_date(item.get("date", ""))
    if item_date is None:
        return 0
    return max(0, (datetime.now(timezone.utc) - item_date).days)


def calculate_final_score(item: dict) -> float:
    """Calculate composite impact score."""

    cost = item.get("cost_score", 2)
    competitive = item.get("competitive_score", 2)
    expectation = item.get("expectation_score", 2)

    # Weights sum to 1.0 and each score is 1-5, so the weighted average is in
    # [1, 5]; scale by 2 to map onto a 0-10 display range.
    base_score = (cost * 0.35 + competitive * 0.35 + expectation * 0.30) * 2

    # Small freshness nudge (max +1.5 for brand new, decaying to 0 over ~1 week)
    # so recency can break ties without dominating the content score.
    days_old = calculate_days_old(item)
    freshness_boost = max(0, 1.5 - (days_old * 0.2))

    return round(min(10, base_score + freshness_boost), 1)


def process_items(raw_items: List[dict]) -> List[dict]:
    """Full processing pipeline."""

    print(f"📊 Processing {len(raw_items)} items...")

    # Score with Claude
    scored_items = score_items_batch(raw_items)

    # Add commercial detection
    for item in scored_items:
        item["commercial_intent"] = detect_commercial_intent(item)
        item["days_old"] = calculate_days_old(item)
        item["final_score"] = calculate_final_score(item)

    # Sort by score
    scored_items.sort(key=lambda x: x.get("final_score", 0), reverse=True)

    return scored_items


def generate_report(items: List[dict], week_str: str) -> dict:
    """Generate final report."""

    if not items:
        return {
            "week": week_str,
            "generated_at": datetime.now().isoformat(),
            "summary": {"total_items": 0, "avg_score": 0, "commercial_intent_items": 0},
            "coverage_breakdown": {},
            "items": []
        }

    sources = {}
    categories = {}
    commercial_count = 0

    for item in items:
        source = item.get("source", "Unknown")
        sources[source] = sources.get(source, 0) + 1

        category = item.get("category", "other")
        categories[category] = categories.get(category, 0) + 1

        if item.get("commercial_intent", {}).get("has_commercial_intent"):
            commercial_count += 1

    avg_score = round(sum(item.get("final_score", 0) for item in items) / len(items), 1) if items else 0

    return {
        "week": week_str,
        "generated_at": datetime.now().isoformat(),
        "summary": {
            "total_items": len(items),
            "avg_score": avg_score,
            "commercial_intent_items": commercial_count,
            "top_category": max(categories, key=categories.get) if categories else None,
            "top_source": max(sources, key=sources.get) if sources else None,
            "note": "Items flagged with ⚠️ have commercial motivation. Filter them out for unbiased view."
        },
        "coverage_breakdown": {
            "by_source": sources,
            "by_category": categories
        },
        "items": items
    }


def main():
    """Main execution pipeline."""

    print("🤖 AI Trends Agent - Production Mode")
    print(f"⏱️  Started at {datetime.now().isoformat()}")

    # Collect data
    print("📡 Collecting data from sources...")
    rss_items = fetch_rss_feeds()
    hn_items = fetch_hacker_news_trending()
    claude_release_items = fetch_claude_release_notes()
    releasebot_items = fetch_releasebot_anthropic()

    all_items = rss_items + hn_items + claude_release_items + releasebot_items
    print(f"  Found {len(rss_items)} RSS items + {len(hn_items)} HN items + "
          f"{len(claude_release_items)} Claude release notes + {len(releasebot_items)} Releasebot items")

    # Deduplicate
    unique_items = deduplicate_items(all_items)
    print(f"  After dedup: {len(unique_items)} unique items")

    # Score items
    print("🧠 Scoring with Claude...")
    processed_items = process_items(unique_items)

    # Generate report
    week_str = (datetime.now() - timedelta(days=datetime.now().weekday())).strftime("%Y-%m-%d")
    report = generate_report(processed_items, week_str)

    # Save report
    output_file = "ai_trends_report.json"
    with open(output_file, "w") as f:
        json.dump(report, f, indent=2)

    print(f"\n✅ Report generated: {output_file}")
    print(f"📊 Summary:")
    print(f"   Total items: {report['summary']['total_items']}")
    print(f"   Avg score: {report['summary']['avg_score']}/10")
    print(f"   Commercial intent: {report['summary']['commercial_intent_items']}")
    print(f"   Top category: {report['summary']['top_category']}")
    print(f"⏱️  Completed at {datetime.now().isoformat()}")

    return report


if __name__ == "__main__":
    main()
