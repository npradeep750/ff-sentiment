import json
from collections import Counter, defaultdict
from decimal import Decimal
import boto3

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table("ff_player_sentiment")

CONFIDENCE_WEIGHT = {"low": 1, "medium": 2, "high": 3}


class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super().default(obj)

def _to_float(val, default=0.0) -> float:
    if isinstance(val, Decimal):
        return float(val)
    try:
        return float(val)
    except (TypeError, ValueError):
        return default

def _aggregate_players(items: list) -> dict:
    grouped = defaultdict(list)
    latest_sync = None

    for item in items:
        pid = item.get("player_id")
        if not pid:
            continue
        grouped[pid].append(item)

        ts = item.get("fetched_at") or ""
        if ts and (latest_sync is None or ts > latest_sync):
            latest_sync = ts

    players = []
    for pid, mentions in grouped.items():
        mentions.sort(
            key=lambda m: m.get("fetched_at") or m.get("timestamp_source") or "",
            reverse=True,
        )

        scores = [_to_float(m.get("sentiment_score")) for m in mentions]
        avg_score = round(sum(scores) / len(scores), 3) if scores else 0.0

        trend_delta = None
        if len(scores) >= 2:
            older_avg = sum(scores[1:]) / len(scores[1:])
            trend_delta = round(scores[0] - older_avg, 3)

        categories = Counter(m.get("category", "rumor") for m in mentions)
        top_category = categories.most_common(1)[0][0]

        conf_values = [
            CONFIDENCE_WEIGHT.get(str(m.get("confidence", "medium")).lower(), 2)
            for m in mentions
        ]
        avg_conf_num = sum(conf_values) / len(conf_values)
        if avg_conf_num >= 2.5:
            avg_confidence = "high"
        elif avg_conf_num >= 1.5:
            avg_confidence = "medium"
        else:
            avg_confidence = "low"

        sample = mentions[0]
        players.append({
            "player_id": pid,
            "player_name": sample.get("player_name", "Unknown"),
            "position": sample.get("position", ""),
            "avg_score": avg_score,
            "trend_delta": trend_delta,
            "mention_count": len(mentions),
            "top_category": top_category,
            "avg_confidence": avg_confidence,
            "last_updated": sample.get("fetched_at", ""),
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
                for m in mentions
            ],
        })

    # Default sort: highest avg sentiment, then most mentions
    players.sort(key=lambda p: (p["avg_score"], p["mention_count"]), reverse=True)
    for idx, player in enumerate(players, start=1):
        player["rank"] = idx

    # Summary KPI cards for the top strip
    biggest_riser = max(players, key=lambda p: p["avg_score"], default=None)
    biggest_faller = min(players, key=lambda p: p["avg_score"], default=None)
    most_talked = max(players, key=lambda p: p["mention_count"], default=None)

    def _brief(p):
        if not p:
            return None
        return {
            "player_id": p["player_id"],
            "player_name": p["player_name"],
            "position": p["position"],
            "avg_score": p["avg_score"],
            "mention_count": p["mention_count"],
        }

    return {
        "summary": {
            "total_players": len(players),
            "total_mentions": len(items),
            "last_updated": latest_sync,
            "biggest_riser": _brief(biggest_riser),
            "biggest_faller": _brief(biggest_faller),
            "most_talked_about": _brief(most_talked),
        },
        "players": players,
    }


def lambda_handler(event, context):
    response = table.scan()
    items = response.get("Items", [])

    while "LastEvaluatedKey" in response:
        response = table.scan(ExclusiveStartKey=response["LastEvaluatedKey"])
        items.extend(response.get("Items", []))

    payload = _aggregate_players(items)

    return {
        "statusCode": 200,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "public, max-age=300",
        },
        "body": json.dumps(payload, cls=DecimalEncoder),
    }