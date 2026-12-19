import json
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from decimal import Decimal
import boto3
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

# 1. Setup DynamoDB and VADER
dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table("ff_player_sentiment")
analyzer = SentimentIntensityAnalyzer()

# Add custom fantasy football slang weights
analyzer.lexicon.update({
    "league winner": 3.0,
    "smash start": 2.5,
    "must start": 2.5,
    "breakout": 2.2,
    "boom": 2.0,
    "buy low": 1.5,
    "cooked": -2.5,
    "bust": -2.5,
    "drop": -2.2,
    "bench": -1.8,
    "fade": -1.8,
    "injury": -2.0,
    "ir": -2.2,
    "out": -1.5,
})

# 2. Starter player dictionary (expand with your roster / top 100 players)
PLAYERS = {
    "cmac": ("christian_mccaffrey", "Christian McCaffrey", "RB"),
    "mccaffrey": ("christian_mccaffrey", "Christian McCaffrey", "RB"),
    "saquon": ("saquon_barkley", "Saquon Barkley", "RB"),
    "bijan": ("bijan_robinson", "Bijan Robinson", "RB"),
    "chase": ("jamarr_chase", "Ja'Marr Chase", "WR"),
    "jefferson": ("justin_jefferson", "Justin Jefferson", "WR"),
    "ceedee": ("ceedee_lamb", "CeeDee Lamb", "WR"),
    "arsb": ("amon_ra_st_brown", "Amon-Ra St. Brown", "WR"),
    "amon-ra": ("amon_ra_st_brown", "Amon-Ra St. Brown", "WR"),
    "btj": ("brian_thomas_jr", "Brian Thomas Jr.", "WR"),
    "puka": ("puka_nacua", "Puka Nacua", "WR"),
    "josh allen": ("josh_allen", "Josh Allen", "QB"),
    "lamar": ("lamar_jackson", "Lamar Jackson", "QB"),
    "gibbs": ("jahmyr_gibbs", "Jahmyr Gibbs", "RB"),
    "henry": ("derrick_henry", "Derrick Henry", "RB"),
}

FEEDS = [
    ("reddit", "https://www.reddit.com/r/fantasyfootball/new.rss"),
    ("espn", "https://www.espn.com/espn/rss/nfl/news"),
]


def fetch_rss_titles(url):
    """Fetches titles from an RSS/Atom feed without needing external packages."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (FF-Sentiment-Pipeline/1.0)"}
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        xml_data = response.read()

    root = ET.fromstring(xml_data)
    titles = []
    # Matches both RSS (<item><title>) and Atom (<entry><title>)
    for elem in root.iter():
        if elem.tag.endswith("title") and elem.text:
            titles.append(elem.text.strip())
    return titles[1:]  # Skip the feed's main title


def lambda_handler(event, context):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    saved_count = 0

    for source, url in FEEDS:
        try:
            titles = fetch_rss_titles(url)
        except Exception as e:
            print(f"Error fetching {source}: {e}")
            continue

        for text in titles:
            text_lower = text.lower()
            matched_ids = set()

            for keyword, (player_id, player_name, position) in PLAYERS.items():
                if keyword in text_lower and player_id not in matched_ids:
                    matched_ids.add(player_id)
                    scores = analyzer.polarity_scores(text)
                    compound = Decimal(str(round(scores["compound"], 4)))

                    item = {
                        "player_id": player_id,
                        "timestamp_source": f"{now_iso}#{source}#{saved_count}",
                        "player_name": player_name,
                        "position": position,
                        "source": source,
                        "sentiment_score": compound,
                        "snippet": text[:300],
                    }
                    table.put_item(Item=item)
                    saved_count += 1

    return {
        "statusCode": 200,
        "body": json.dumps({"message": f"Saved {saved_count} player mentions."}),
    }
