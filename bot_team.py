import json
import os
from datetime import datetime, timezone
import requests

# ==========================================
# BOT 1: DATA FETCHER (ESPN Scoreboard & Injuries)
# ==========================================
def fetch_nba_slate():
    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
    res = requests.get(url, timeout=15)
    res.raise_for_status()
    return res.json().get("events", [])


def fetch_team_stats(team_id):
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/statistics"
    res = requests.get(url, timeout=15)
    if res.status_code != 200:
        return {}
    return res.json()


# ==========================================
# BOT 2: MATCHUP & DEFENSIVE CALCULATOR
# ==========================================
def calculate_matchup_edge(home_team, away_team, market_prob_home):
    """
    Compares baseline defensive/scoring metrics and injury penalties
    against the implied market probability.
    """
    # Example baseline ratings (replace/expand with live parsed ESPN splits)
    home_def_rating = home_team.get("def_rating", 112.0)
    away_def_rating = away_team.get("def_rating", 112.0)
    home_injury_penalty = home_team.get("injury_penalty", 0.0)
    away_injury_penalty = away_team.get("injury_penalty", 0.0)

    # Lower defensive rating = stronger defense
    def_advantage = (away_def_rating - home_def_rating) * 0.015
    injury_net = away_injury_penalty - home_injury_penalty
    home_court = 0.03

    model_prob_home = max(0.05, min(0.95, 0.50 + def_advantage + injury_net + home_court))
    edge = round((model_prob_home - market_prob_home) * 100, 2)

    return {
        "model_prob_home": round(model_prob_home * 100, 1),
        "market_prob_home": round(market_prob_home * 100, 1),
        "edge_pct": edge,
    }


# ==========================================
# BOT 3: RISK TIER FILTER (Small / Steady / Deeper)
# ==========================================
def assign_risk_tier(edge_pct, model_prob):
    if edge_pct >= 6.0 and model_prob >= 62.0:
        return "Steady (Core)"
    elif edge_pct >= 3.5 and model_prob >= 55.0:
        return "Small (Conservative)"
    elif edge_pct >= 8.0:
        return "Deeper (High Upside)"
    return "Pass"


# ==========================================
# TEAM ORCHESTRATOR
# ==========================================
def run_bot_team():
    events = fetch_nba_slate()
    output_plays = []

    for event in events:
        comp = event.get("competitions", [{}])[0]
        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue

        home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        home_name = home["team"]["displayName"]
        away_name = away["team"]["displayName"]

        # Pull odds if embedded in ESPN feed, otherwise default 50% placeholder
        odds_list = comp.get("odds", [])
        implied_home = 0.50
        if odds_list and "homeTeamOdds" in odds_list[0]:
            ml = odds_list[0]["homeTeamOdds"].get("moneyLine")
            if isinstance(ml, (int, float)) and ml != 0:
                implied_home = (-ml / (-ml + 100)) if ml < 0 else (100 / (ml + 100))

        calc = calculate_matchup_edge(
            {"name": home_name, "def_rating": 110.5, "injury_penalty": 0.0},
            {"name": away_name, "def_rating": 114.0, "injury_penalty": 0.02},
            implied_home,
        )

        tier = assign_risk_tier(calc["edge_pct"], calc["model_prob_home"])

        output_plays.append({
            "matchup": f"{away_name} @ {home_name}",
            "home_team": home_name,
            "away_team": away_name,
            "model_home_win_pct": calc["model_prob_home"],
            "market_home_win_pct": calc["market_prob_home"],
            "edge_pct": calc["edge_pct"],
            "tier": tier,
        })

    report = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_games": len(output_plays),
        "plays": sorted(output_plays, key=lambda x: x["edge_pct"], reverse=True),
    }

    with open("live_edges.json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print(f"Saved {len(output_plays)} matchups to live_edges.json")


if __name__ == "__main__":
    run_bot_team()
