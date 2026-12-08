Here is the complete code you can copy and paste into your GitHub repository.

### 1. Paste into `bot_team.py`

```python
import json
import math
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
import requests

STATE_FILE = "learning_state.json"
OUTPUT_FILE = "live_edges.json"

# Add or swap local team/city beat RSS feeds and public social RSS feeds
LOCAL_NEWS_FEEDS = [
    "https://www.espn.com/espn/rss/nba/news",
    "https://www.espn.com/espn/rss/nfl/news",
]

SOCIAL_FEEDS = [
    "https://www.reddit.com/r/nba/.rss",
    "https://www.reddit.com/r/nfl/.rss",
]


# ==========================================
# PEER LEARNING MEMORY (Self-Tuning + Notes)
# ==========================================
def load_learning_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "weights": {
            "def_weight": 0.018,
            "injury_weight": 1.10,
            "form_weight": 0.012,
            "home_court": 0.028,
            "sentiment_weight": 0.015,
        },
        "peer_lessons": [
            "Weight late scratch/questionable tags higher within 2 hours of tip-off/kickoff.",
            "Discount hype-heavy social posts unless backed by beat reporters or injury reports.",
        ],
        "history": [],
    }


def save_learning_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def settle_and_learn_from_history(events, state):
    """
    Compares completed games against prior model predictions,
    updates error metrics, and nudges weights over time.
    """
    completed_scores = {}
    for ev in events:
        comp = ev.get("competitions", [{}])[0]
        status_type = comp.get("status", {}).get("type", {})
        if not status_type.get("completed"):
            continue

        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue

        home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        try:
            h_score = float(home.get("score", 0))
            a_score = float(away.get("score", 0))
        except (TypeError, ValueError):
            continue

        game_key = f"{away['team']['displayName']} @ {home['team']['displayName']}"
        completed_scores[game_key] = 1.0 if h_score > a_score else 0.0

    weights = state["weights"]
    updated_count = 0

    for item in state.get("history", []):
        if item.get("settled"):
            continue
        actual = completed_scores.get(item.get("matchup"))
        if actual is None:
            continue

        pred = item["model_prob_home"] / 100.0
        error = actual - pred
        item["actual_home_win"] = actual
        item["error"] = round(error, 4)
        item["settled"] = True
        updated_count += 1

        step = 0.002 * error
        weights["home_court"] = round(max(0.0, min(0.06, weights["home_court"] + step)), 5)
        weights["def_weight"] = round(max(0.005, min(0.04, weights["def_weight"] + abs(step) * 0.25)), 5)

    if updated_count > 0:
        recent = [h for h in state["history"] if h.get("settled")][-20:]
        mae = round(sum(abs(h["error"]) for h in recent) / len(recent), 3)
        lesson = f"Settled {updated_count} game(s); rolling 20-game MAE is {mae}. Adjusted home/def weights."
        state["peer_lessons"] = (state.get("peer_lessons", []) + [lesson])[-10:]


# ==========================================
# BOT 1: RESEARCHER (ESPN, Local News, Social)
# ==========================================
def fetch_rss_headlines(urls, limit_per_feed=8):
    headers = {"User-Agent": "SSP-OddsBotTeam/1.0"}
    headlines = []
    for url in urls:
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            for item in root.findall(".//item")[:limit_per_feed]:
                title = (item.findtext("title") or "").strip()
                pub_date = (item.findtext("pubDate") or "").strip()
                if title:
                    headlines.append({"title": title, "published": pub_date, "source": url})
        except Exception:
            continue
    return headlines


def score_text_signals(team_name, headlines):
    t_lower = team_name.lower()
    keywords_team = [w for w in t_lower.split() if len(w) > 3]
    injury_terms = [
        "out", "doubtful", "questionable", "injury", "injured",
        "ruled out", "ankle", "hamstring", "knee", "concussion", "suspension"
    ]
    boost_terms = ["cleared", "probable", "active", "returns", "upgraded"]

    injury_penalty = 0.0
    sentiment_delta = 0.0
    matched_notes = []

    for h in headlines:
        text = h["title"].lower()
        if any(k in text for k in keywords_team):
            matched_notes.append(h["title"])
            if any(term in text for term in injury_terms):
                injury_penalty += 0.025
                sentiment_delta -= 0.4
            if any(term in text for term in boost_terms):
                injury_penalty = max(0.0, injury_penalty - 0.015)
                sentiment_delta += 0.3

    return {
        "injury_penalty": min(0.12, round(injury_penalty, 4)),
        "sentiment_score": round(max(-2.0, min(2.0, sentiment_delta)), 3),
        "notes": matched_notes[:3],
    }


def fetch_espn_scoreboard():
    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
    res = requests.get(url, timeout=15)
    res.raise_for_status()
    return res.json().get("events", [])


def extract_team_metrics(competitor, headlines):
    team_obj = competitor.get("team", {})
    name = team_obj.get("displayName", "Unknown")
    record_items = competitor.get("records", [])

    win_pct = 0.50
    for rec in record_items:
        if rec.get("type") == "total" and rec.get("summary"):
            parts = rec["summary"].split("-")
            if len(parts) == 2:
                try:
                    w, l = float(parts[0]), float(parts[1])
                    if w + l > 0:
                        win_pct = w / (w + l)
                except ValueError:
                    pass

    form_index = (win_pct - 0.50) * 20.0
    def_proxy = 112.0 - (form_index * 0.35)
    signals = score_text_signals(name, headlines)

    return {
        "name": name,
        "win_pct": round(win_pct, 3),
        "form_index": round(form_index, 2),
        "def_proxy": round(def_proxy, 2),
        "injury_penalty": signals["injury_penalty"],
        "sentiment_score": signals["sentiment_score"],
        "research_notes": signals["notes"],
    }


# ==========================================
# BOT 2: PRECISION CALCULATOR & EDGE ENGINE
# ==========================================
def american_to_implied_prob(ml):
    if not isinstance(ml, (int, float)) or ml == 0:
        return None
    return (-ml / (-ml + 100.0)) if ml < 0 else (100.0 / (ml + 100.0))


def calculate_precision_edge(home_m, away_m, raw_home_prob, raw_away_prob, weights):
    if raw_home_prob and raw_away_prob and (raw_home_prob + raw_away_prob) > 0:
        fair_home_prob = raw_home_prob / (raw_home_prob + raw_away_prob)
    elif raw_home_prob:
        fair_home_prob = raw_home_prob
    else:
        fair_home_prob = 0.50

    def_diff = (away_m["def_proxy"] - home_m["def_proxy"]) * weights["def_weight"]
    form_diff = (home_m["form_index"] - away_m["form_index"]) * weights["form_weight"]
    injury_diff = (away_m["injury_penalty"] - home_m["injury_penalty"]) * weights["injury_weight"]
    sentiment_diff = (home_m["sentiment_score"] - away_m["sentiment_score"]) * weights["sentiment_weight"]

    logit_shift = def_diff + form_diff + injury_diff + sentiment_diff + weights["home_court"]
    model_prob_home = 1.0 / (1.0 + math.exp(-logit_shift * 4.0))
    model_prob_home = max(0.05, min(0.95, model_prob_home))

    edge_pct = round((model_prob_home - fair_home_prob) * 100.0, 2)

    b = 1.0
    p = model_prob_home
    q = 1.0 - p
    quarter_kelly_pct = max(0.0, round(((b * p - q) / b) * 25.0, 2))

    return {
        "model_prob_home": round(model_prob_home * 100.0, 1),
        "fair_market_prob_home": round(fair_home_prob * 100.0, 1),
        "edge_pct": edge_pct,
        "quarter_kelly_stake_pct": quarter_kelly_pct,
    }


# ==========================================
# BOT 3: RISK TIER & REVIEWER
# ==========================================
def assign_tier(edge_pct, model_prob, total_notes):
    if edge_pct >= 5.5 and model_prob >= 60.0 and total_notes >= 1:
        return "Steady (Core)"
    elif edge_pct >= 3.0 and model_prob >= 54.0:
        return "Small (Conservative)"
    elif edge_pct >= 7.5:
        return "Deeper (High Upside)"
    return "Pass"


# ==========================================
# TEAM RUNNER
# ==========================================
def run_team():
    state = load_learning_state()
    events = fetch_espn_scoreboard()

    settle_and_learn_from_history(events, state)

    local_news = fetch_rss_headlines(LOCAL_NEWS_FEEDS)
    social_posts = fetch_rss_headlines(SOCIAL_FEEDS)
    all_research = local_news + social_posts

    plays = []
    for event in events:
        comp = event.get("competitions", [{}])[0]
        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue

        home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        home_m = extract_team_metrics(home, all_research)
        away_m = extract_team_metrics(away, all_research)

        raw_home_prob = None
        raw_away_prob = None
        odds_list = comp.get("odds", [])
        if odds_list:
            h_odds = odds_list[0].get("homeTeamOdds", {})
            a_odds = odds_list[0].get("awayTeamOdds", {})
            raw_home_prob = american_to_implied_prob(h_odds.get("moneyLine"))
            raw_away_prob = american_to_implied_prob(a_odds.get("moneyLine"))

        calc = calculate_precision_edge(home_m, away_m, raw_home_prob, raw_away_prob, state["weights"])
        notes_combined = home_m["research_notes"] + away_m["research_notes"]
        tier = assign_tier(calc["edge_pct"], calc["model_prob_home"], len(notes_combined))

        matchup_str = f"{away_m['name']} @ {home_m['name']}"
        plays.append({
            "matchup": matchup_str,
            "home_team": home_m["name"],
            "away_team": away_m["name"],
            "model_home_win_pct": calc["model_prob_home"],
            "fair_market_home_win_pct": calc["fair_market_prob_home"],
            "edge_pct": calc["edge_pct"],
            "quarter_kelly_stake_pct": calc["quarter_kelly_stake_pct"],
            "tier": tier,
            "home_def_proxy": home_m["def_proxy"],
            "away_def_proxy": away_m["def_proxy"],
            "home_injury_penalty": home_m["injury_penalty"],
            "away_injury_penalty": away_m["injury_penalty"],
            "research_headlines": notes_combined[:4],
        })

        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        already_logged = any(
            h.get("matchup") == matchup_str and h.get("date") == today_str
            for h in state.get("history", [])
        )
        if not already_logged:
            state.setdefault("history", []).append({
                "date": today_str,
                "matchup": matchup_str,
                "model_prob_home": calc["model_prob_home"],
                "edge_pct": calc["edge_pct"],
                "settled": False,
            })

    state["history"] = state.get("history", [])[-200:]
    save_learning_state(state)

    report = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "research_items_scanned": len(all_research),
        "active_weights": state["weights"],
        "peer_lessons": state["peer_lessons"][-5:],
        "total_games": len(plays),
        "plays": sorted(plays, key=lambda x: x["edge_pct"], reverse=True),
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print(f"Updated {OUTPUT_FILE} and {STATE_FILE} ({len(plays)} games, {len(all_research)} research items).")


if __name__ == "__main__":
    run_team()

```

---

### 2. Paste into `.github/workflows/run_bots.yml`

```yaml
name: Run Odds Bot Team

on:
  schedule:
    - cron: "*/30 * * * *" # Runs every 30 minutes; change to */15 or */5 for faster runs
  workflow_dispatch:

permissions:
  contents: write

jobs:
  run-bots:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repo
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install dependencies
        run: pip install requests

      - name: Run bot team
        run: python bot_team.py

      - name: Commit updated edges and learning state
        run: |
          git config user.name "OddsBotTeam"
          git config user.email "bot@users.noreply.github.com"
          git add live_edges.json learning_state.json
          git commit -m "Update live_edges.json and learning_state.json" || exit 0
          git push

```
