import hashlib
import html
import json
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import boto3

GEMINI_MODELS = [
    "gemini-3.5-flash-lite",  # Fastest free-tier option, less congested
    "gemini-3.1-flash-lite",  # Secondary fallback
    "gemini-3.8-flash",       # Last fallback
]


def _load_local_env():
    """Load ff-sentiment/.env when running locally; skipped in AWS Lambda."""
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_local_env()

# --- AWS & Gemini Configuration ---
TABLE_NAME = os.environ.get("TABLE_NAME", "ff_player_sentiment")
SNAPSHOT_BUCKET = os.environ.get("SNAPSHOT_BUCKET", "")
SNAPSHOT_KEY = os.environ.get("SNAPSHOT_KEY", "data.json")
MAX_MENTIONS_PER_PLAYER = 10

RSS_FEEDS = {
    "espn_rss": "https://www.espn.com/espn/rss/nfl/news",
    "cbs": "https://www.cbssports.com/rss/headlines/nfl/",
    "yahoo": "https://sports.yahoo.com/nfl/rss.xml",
    "pft": "https://www.nbcsports.com/profootballtalk.rss",
}
ESPN_NEWS_API = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/news?limit=50"
SLEEPER_PLAYERS_URL = "https://api.sleeper.app/v1/players/nfl"

VALID_POSITIONS = {"QB", "RB", "WR", "TE"}
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)
s3 = boto3.client("s3")

# Cached across warm Lambda invocations
SLEEPER_PLAYERS = {}
NAME_TO_PLAYER_ID = {}


class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super().default(obj)


def _http_get_text(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _clean_text(raw: str) -> str:
    if not raw:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", html.unescape(raw))
    return re.sub(r"\s+", " ", no_tags).strip()


def load_sleeper_players():
    """Fetch active QB/RB/WR/TE metadata from Sleeper and build lookup maps."""
    raw = json.loads(_http_get_text(SLEEPER_PLAYERS_URL, timeout=20))
    players = {}
    name_index = {}

    for pid, info in raw.items():
        pos = info.get("position")
        if pos not in VALID_POSITIONS or not info.get("active"):
            continue
        full_name = (
            info.get("full_name")
            or f"{info.get('first_name', '')} {info.get('last_name', '')}".strip()
        )
        if not full_name:
            continue

        players[pid] = {
            "player_id": pid,
            "full_name": full_name,
            "position": pos,
            "team": info.get("team") or "FA",
            "espn_id": str(info["espn_id"]) if info.get("espn_id") else None,
            "injury_status": info.get("injury_status"),
            "injury_notes": info.get("injury_notes"),
            "depth_chart_order": info.get("depth_chart_order"),
        }
        norm = full_name.lower()
        if len(norm) >= 5:
            name_index[norm] = pid

    return players, name_index


def _extract_mentions_from_text(source: str, text: str, name_index: dict, players: dict) -> list:
    lower = text.lower()
    found = []
    seen_pids = set()

    for norm_name, pid in name_index.items():
        if pid in seen_pids:
            continue
        if norm_name in lower:
            if re.search(rf"\b{re.escape(norm_name)}\b", lower):
                p = players[pid]
                found.append({
                    "player_id": pid,
                    "player_name": p["full_name"],
                    "position": p["position"],
                    "source": source,
                    "snippet": text[:400],
                })
                seen_pids.add(pid)
    return found


def fetch_raw_mentions(players: dict, name_index: dict) -> list:
    """Scrape ESPN NFL News API and RSS feeds for active offensive player mentions."""
    mentions = []
    espn_id_map = {p["espn_id"]: pid for pid, p in players.items() if p.get("espn_id")}

    # 1. ESPN NFL News JSON API
    try:
        data = json.loads(_http_get_text(ESPN_NEWS_API, timeout=15))
        for article in data.get("articles", []):
            headline = _clean_text(article.get("headline", ""))
            desc = _clean_text(article.get("description", ""))
            snippet = f"{headline} — {desc}" if desc else headline
            if not snippet:
                continue

            matched = False
            for cat in article.get("categories", []):
                athlete_id = str(cat.get("athleteId", ""))
                if athlete_id in espn_id_map:
                    pid = espn_id_map[athlete_id]
                    p = players[pid]
                    mentions.append({
                        "player_id": pid,
                        "player_name": p["full_name"],
                        "position": p["position"],
                        "source": "espn_api",
                        "snippet": snippet[:400],
                    })
                    matched = True

            if not matched:
                mentions.extend(
                    _extract_mentions_from_text("espn_api", snippet, name_index, players)
                )
    except Exception as e:
        print(f"ESPN API fetch failed: {e}")

    # 2. RSS Feeds
    for source, url in RSS_FEEDS.items():
        try:
            xml_text = _http_get_text(url, timeout=15)
            root = ET.fromstring(xml_text)
            for item in root.findall(".//item"):
                title = _clean_text(item.findtext("title", ""))
                desc = _clean_text(item.findtext("description", ""))
                snippet = f"{title} — {desc}" if desc else title
                if snippet:
                    mentions.extend(
                        _extract_mentions_from_text(source, snippet, name_index, players)
                    )
        except Exception as e:
            print(f"RSS fetch failed for {source}: {e}")

    return mentions


def _call_gemini_json(prompt: str, timeout: int = 30) -> dict:
    api_key = os.environ["GEMINI_API_KEY"]
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    body = json.dumps(payload).encode("utf-8")
    last_err = None

    for model in GEMINI_MODELS:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        for attempt in range(2):
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(raw_text)
            except urllib.error.HTTPError as e:
                last_err = f"{model} HTTP {e.code}"
                if e.code in (429, 500, 503, 504):
                    time.sleep(2 ** (attempt + 1))
                    continue
                break
            except Exception as e:
                last_err = f"{model} {e}"
                time.sleep(2 ** (attempt + 1))

    raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")


def item_exists(player_id: str, sort_key: str) -> bool:
    resp = table.get_item(
        Key={"player_id": player_id, "timestamp_source": sort_key},
        ProjectionExpression="player_id",
    )
    return "Item" in resp


def make_sort_key(player_id: str, source: str, text: str) -> str:
    digest = hashlib.sha256(f"{player_id}:{source}:{text}".encode("utf-8")).hexdigest()[:12]
    return f"{source}#{digest}"


def run_agentic_scorer(new_items: list, sleeper_players: dict) -> dict:
    if not new_items:
        return {}

    initial_prompt = (
        "You are a fantasy football analyst. For each item, score the sentiment "
        "specifically for THAT player's fantasy football value from -1.0 (very bad, "
        "e.g., season-ending injury, benched) to +1.0 (very good, e.g., promoted to "
        "starter, breakout performance). Use 0.0 for neutral or irrelevant mentions.\n"
        "Return ONLY a JSON object mapping each 'id' to:\n"
        '{"score": float, "category": "injury"|"usage"|"trade"|"performance"|"rumor"|"irrelevant", '
        '"confidence": "low"|"medium"|"high", "reason": "1 short sentence"}.\n\n'
        f"Items:\n{json.dumps([{k: i[k] for k in ('id', 'player', 'pos', 'text')} for i in new_items])}"
    )
    results = _call_gemini_json(initial_prompt)

    low_conf = []
    for item in new_items:
        res = results.get(item["id"], {})
        if res.get("confidence") == "low":
            meta = sleeper_players.get(item["player_id"], {})
            low_conf.append({
                "id": item["id"],
                "player": item["player"],
                "pos": item["pos"],
                "text": item["text"],
                "sleeper_injury_status": meta.get("injury_status"),
                "sleeper_injury_notes": meta.get("injury_notes"),
                "depth_chart_order": meta.get("depth_chart_order"),
                "initial_score": res.get("score"),
            })

    if low_conf:
        verify_prompt = (
            "You previously flagged these fantasy football news items as low confidence. "
            "Use the added Sleeper roster/injury metadata to verify and finalize each score. "
            "Return ONLY a JSON object mapping each 'id' to:\n"
            '{"score": float, "category": str, "confidence": "medium"|"high", '
            '"reason": "1 short sentence referencing the context"}.\n\n'
            f"Items:\n{json.dumps(low_conf)}"
        )
        try:
            verified = _call_gemini_json(verify_prompt)
            results.update(verified)
        except Exception as e:
            print(f"Verification pass failed (keeping initial scores): {e}")

    return results


def _to_float(val, default=0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _build_snapshot_payload() -> dict:
    """Scan DynamoDB and build the pre-computed JSON payload for the frontend."""
    items = []
    resp = table.scan()
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))

    grouped = defaultdict(list)
    for item in items:
        grouped[item["player_id"]].append(item)

    players = []
    last_updated = ""
    for pid, mentions in grouped.items():
        mentions.sort(key=lambda m: m.get("fetched_at", ""), reverse=True)
        latest = mentions[0]
        if latest.get("fetched_at", "") > last_updated:
            last_updated = latest.get("fetched_at", "")

        scores = [_to_float(m.get("sentiment_score")) for m in mentions]
        avg_score = round(sum(scores) / len(scores), 3) if scores else 0.0
        top_category = Counter(m.get("category", "rumor") for m in mentions).most_common(1)[0][0]
        has_high_conf = any(m.get("confidence") == "high" for m in mentions)

        players.append({
            "player_id": pid,
            "player_name": latest.get("player_name", ""),
            "position": latest.get("position", ""),
            "avg_score": avg_score,
            "mention_count": len(mentions),
            "top_category": top_category,
            "has_high_confidence": has_high_conf,
            "last_fetched_at": latest.get("fetched_at", ""),
            "mentions": [
                {
                    "source": m.get("source", ""),
                    "snippet": m.get("snippet", ""),
                    "score": round(_to_float(m.get("sentiment_score")), 3),
                    "category": m.get("category", "rumor"),
                    "confidence": m.get("confidence", "medium"),
                    "reason": m.get("reason", ""),
                    "fetched_at": m.get("fetched_at", ""),
                }
                for m in mentions[:MAX_MENTIONS_PER_PLAYER]
            ],
        })

    players.sort(key=lambda p: (p["avg_score"], p["mention_count"]), reverse=True)

    riser = max(players, key=lambda p: p["avg_score"], default=None)
    faller = min(players, key=lambda p: p["avg_score"], default=None)
    most_talked = max(players, key=lambda p: p["mention_count"], default=None)

    summary = {
        "players_tracked": len(players),
        "total_mentions": len(items),
        "last_updated": last_updated or datetime.now(timezone.utc).isoformat(),
        "biggest_riser": (
            {
                "player_id": riser["player_id"],
                "player_name": riser["player_name"],
                "avg_score": riser["avg_score"],
            }
            if riser
            else None
        ),
        "biggest_faller": (
            {
                "player_id": faller["player_id"],
                "player_name": faller["player_name"],
                "avg_score": faller["avg_score"],
            }
            if faller
            else None
        ),
        "most_talked_about": (
            {
                "player_id": most_talked["player_id"],
                "player_name": most_talked["player_name"],
                "mention_count": most_talked["mention_count"],
            }
            if most_talked
            else None
        ),
    }

    return {"summary": summary, "players": players}


def write_snapshot_to_s3() -> int:
    """Upload pre-computed data.json to S3 for instant CloudFront delivery."""
    if not SNAPSHOT_BUCKET:
        print("SNAPSHOT_BUCKET not set; skipping S3 snapshot upload.")
        return 0

    payload = _build_snapshot_payload()
    body = json.dumps(payload, cls=DecimalEncoder, separators=(",", ":")).encode("utf-8")
    s3.put_object(
        Bucket=SNAPSHOT_BUCKET,
        Key=SNAPSHOT_KEY,
        Body=body,
        ContentType="application/json",
        CacheControl="public, max-age=300",
    )
    print(
        f"Uploaded s3://{SNAPSHOT_BUCKET}/{SNAPSHOT_KEY} "
        f"({len(body)} bytes, {len(payload['players'])} players)"
    )
    return len(body)


def lambda_handler(event, context):
    global SLEEPER_PLAYERS, NAME_TO_PLAYER_ID
    fetched_at = datetime.now(timezone.utc).isoformat()

    if not SLEEPER_PLAYERS:
        SLEEPER_PLAYERS, NAME_TO_PLAYER_ID = load_sleeper_players()

    raw_mentions = fetch_raw_mentions(SLEEPER_PLAYERS, NAME_TO_PLAYER_ID)
    print(f"Loaded {len(SLEEPER_PLAYERS)} players, {len(raw_mentions)} raw mentions")

    pending = []
    seen_in_run = set()
    for m in raw_mentions:
        sort_key = make_sort_key(m["player_id"], m["source"], m["snippet"])
        dedup_id = (m["player_id"], sort_key)
        if dedup_id in seen_in_run:
            continue
        seen_in_run.add(dedup_id)
        if not item_exists(m["player_id"], sort_key):
            pending.append({**m, "sort_key": sort_key, "fetched_at": fetched_at})

    print(f"Pending unseen mentions: {len(pending)}")

    written = 0
    BATCH_SIZE = 25
    for i in range(0, len(pending), BATCH_SIZE):
        batch = pending[i : i + BATCH_SIZE]
        agent_input = [
            {
                "id": m["sort_key"],
                "player_id": m["player_id"],
                "player": m["player_name"],
                "pos": m["position"],
                "text": m["snippet"],
            }
            for m in batch
        ]

        try:
            scores = run_agentic_scorer(agent_input, SLEEPER_PLAYERS)
        except Exception as e:
            print(f"Agent batch failed: {e}")
            continue

        for m in batch:
            s = scores.get(m["sort_key"])
            if not s:
                continue
            table.put_item(
                Item={
                    "player_id": m["player_id"],
                    "timestamp_source": m["sort_key"],
                    "player_name": m["player_name"],
                    "position": m["position"],
                    "source": m["source"],
                    "snippet": m["snippet"],
                    "fetched_at": m["fetched_at"],
                    "sentiment_score": Decimal(str(round(float(s.get("score", 0.0)), 3))),
                    "category": s.get("category", "rumor"),
                    "confidence": s.get("confidence", "medium"),
                    "reason": s.get("reason", ""),
                }
            )
            written += 1

    snapshot_bytes = write_snapshot_to_s3()

    return {
        "statusCode": 200,
        "body": json.dumps({
            "pending": len(pending),
            "written": written,
            "snapshot_bytes": snapshot_bytes,
        }),
    }
