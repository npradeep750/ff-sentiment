# Fantasy Football Sentiment Pipeline (AWS Serverless)

A zero-cost, end-to-end serverless data pipeline that ingests NFL news every 4 hours, scores player sentiment using a custom fantasy-weighted VADER lexicon, and serves a live public dashboard via CloudFront.

**Live Dashboard:** [https://d2gze7u52fdgci.cloudfront.net/](https://d2gze7u52fdgci.cloudfront.net/)

![Dashboard Screenshot](assets/dashboard.png)

## Architecture

```mermaid
flowchart LR
    subgraph Sources["External Data Sources"]
        SL[Sleeper API<br/>Player Metadata]
        ES[ESPN NFL News API]
        RSS[RSS Feeds<br/>ESPN / CBS / Yahoo / PFT]
    end

    subgraph AWS["AWS Serverless Pipeline (Free Tier)"]
        EB[Amazon EventBridge<br/>Every 4 Hours] --> L1[Lambda: ff-sentiment-ingestor<br/>VADER + SHA-256 Dedup]
        L1 -->|Write| DDB[(Amazon DynamoDB<br/>ff_player_sentiment)]
        DDB -->|Read| L2[Lambda: ff-sentiment-api<br/>Function URL]
        S3[(Amazon S3<br/>Private Bucket)] -->|OAC| CF[Amazon CloudFront<br/>HTTPS Dashboard]
    end

    SL --> L1
    ES --> L1
    RSS --> L1
    CF -->|Fetch JSON| L2
    U[User Browser] --> CF
```

1. **Ingestion (`ff-sentiment-ingestor`):** Triggered every 4 hours by **Amazon EventBridge**. Pulls active offensive players (`QB`, `RB`, `WR`, `TE`) and ESPN ID mappings from the Sleeper API, then fetches headlines from ESPN's NFL News API and RSS feeds (ESPN, CBS, Yahoo, ProFootballTalk).
2. **Sentiment & Deduplication:** Scores headlines with **VADER** tuned with custom fantasy football slang (e.g., `"league winner"`, `"smash start"`, `"cooked"`, `"fade"`). Generates a SHA-256 hash (`player_id:source:text`) as the DynamoDB sort key suffix to guarantee idempotent writes across runs.
3. **Storage:** Stores mentions in **Amazon DynamoDB** (`ff_player_sentiment`).
4. **API & Frontend:** A read-only **Lambda Function URL** (`ff-sentiment-api`) serves JSON to a static **Chart.js** dashboard hosted in a private **Amazon S3** bucket behind **Amazon CloudFront** (OAC + HTTPS).

## Key Engineering Highlights

- **Idempotent Writes:** SHA-256 content hashing prevents duplicate headlines from inflating player mention counts when feeds overlap across 4-hour cycles.
- **Cold-Start Optimization:** Sleeper player metadata and ESPN ID mappings are cached in global Lambda memory across warm invocations, keeping runtime around ~5 seconds at 256 MB.
- **Security & Cost:** Private S3 bucket with Origin Access Control (OAC), read-only IAM policy on the API Lambda, and CORS restricted to the CloudFront domain—all operating within the **AWS Always Free Tier**.

## Repo Structure

- `lambdas/ingestor/` — EventBridge-triggered scraper, Sleeper mapper, and VADER scorer
- `lambdas/api/` — Read-only DynamoDB scan endpoint exposed via Lambda Function URL
- `frontend/index.html` — Static Chart.js dashboard with search, position, and source filters
- `assets/dashboard.png` — AWS serverless architecture diagram showing external data sources, EventBridge/Lambda ingestion, DynamoDB storage, and S3/CloudFront delivery

## Local / Deployment Notes

1. Package `vaderSentiment` into a Lambda Layer (or zip deployment) for `ff-sentiment-ingestor` (Python 3.12, 256 MB memory, 30s timeout).
2. Attach DynamoDB write permissions to the ingestor role and `AmazonDynamoDBReadOnlyAccess` to the API role.
3. Replace `API_URL` in `frontend/index.html` with your `ff-sentiment-api` Function URL and upload to S3.
