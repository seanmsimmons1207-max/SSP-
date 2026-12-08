import json
import math
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
import requests

STATE_FILE = "learning_state.json"
LIVE_DATA_FILE = "live_edges.json"
PREGAME_WINDOW_SEC = 5 * 60

NEWS_AND_SOCIAL_FEEDS = [
    "https://www.espn.com/espn/rss/nba/news",
    "https://www.espn.com/espn/rss/nfl/news",
    "https://www.reddit.com/r/nba/.rss",
    "https://www.reddit.com/r/nfl/.rss",
]

SCOREBOARD_URLS = {
    "NBA": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
    "NFL": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
}


def load_state():
    default_weights = {
        "def_weight": 0.018,
        "injury_weight": 1.15,
        "form_weight": 0.012,
        "rest_weight": 0.020,
        "home_court": 0.028,
        "sentiment_weight": 0.012,
    }
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            for k, v in default_weights.items():
                data.setdefault("weights", {}).setdefault(k, v)
            data.setdefault("peer_lessons", [])
            data.setdefault("history", [])
            return data
    return {
        "weights": default_weights,
        "peer_lessons": [
            "Check late scratch/questionable updates inside the 5-minute pre-game window.",
            "Separate confirmed OUT/ruled-out tags from questionable/day-to-day news.",
            "Track Brier calibration error and closing probability delta to tune weights safely.",
        ],
        "history": [],
    }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def load_previous_games():
    if os.path.exists(LIVE_DATA_FILE):
        try:
            with open(LIVE_DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {
                    g["gameId"]: g
                    for g in data.get("tracked_games", [])
                    if g.get("gameId")
                }
        except Exception:
            return {}
    return {}


def fetch_headlines(urls, limit_per_feed=10):
    headers = {"User-Agent": "SSP-OddsBot/3.0"}
    headlines = []
    seen = set()
    for url in urls:
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            for item in root.findall(".//item")[:limit_per_feed]:
                title = (item.findtext("title") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                if title and title not in seen:
                    seen.add(title)
                    headlines.append({"title": title, "published": pub})
        except Exception:
            continue
    return headlines


def score_text_signals(team_name, headlines):
    words = [w.lower() for w in team_name.split() if len(w) > 3]
    hard_out_terms = ["ruled out", "out for", "season-ending", "torn", "surgery", "suspended", "will not play", "dnp"]
    soft_doubt_terms = ["doubtful", "questionable", "day-to-day", "ankle", "hamstring", "knee", "concussion", "illness", "injury"]
    boost_terms = ["cleared", "probable", "active", "returns", "upgraded", "starting", "full participant"]

    injury_penalty = 0.0
    sentiment_delta = 0.0
    notes = []

    for h in headlines:
        title = h["title"]
        low = title.lower()
        if any(k in low for k in words):
            notes.append(title)
            if any(t in low for t in hard_out_terms):
                injury_penalty += 0.035
                sentiment_delta -= 0.5
            elif any(t in low for t in soft_doubt_terms):
                injury_penalty += 0.015
                sentiment_delta -= 0.25
            if any(t in low for t in boost_terms):
                injury_penalty = max(0.0, injury_penalty - 0.020)
                sentiment_delta += 0.3

    return {
        "injury_penalty": min(0.14, round(injury_penalty, 4)),
        "sentiment_score": round(max(-2.0, min(2.0, sentiment_delta)), 3),
        "notes": notes[:3],
    }


def parse_athlete_stats(group_name, labels, raw_stats, sport):
    stats = {
        "pts": 0.0,
        "reb": 0.0,
        "ast": 0.0,
        "tpm": 0.0,
        "passYds": 0.0,
        "recYds": 0.0,
        "rushYds": 0.0,
    }
    norm_labels = [str(x).lower() for x in (labels or [])]
    grp = str(group_name or "").lower()

    for idx, val in enumerate(raw_stats or []):
        lbl = norm_labels[idx] if idx < len(norm_labels) else ""
        try:
            num = float(str(val).split("-")[0])
        except ValueError:
            continue

        if sport == "NBA":
            if lbl == "pts":
                stats["pts"] = num
            elif lbl == "reb":
                stats["reb"] = num
            elif lbl == "ast":
                stats["ast"] = num
            elif lbl in ("3pm", "fg3m"):
                stats["tpm"] = num
        elif sport == "NFL":
            if lbl in ("yds", "pass yds", "passing yards") or ("yd" in lbl and "passing" in grp):
                if "pass" in grp or "pass" in lbl:
                    stats["passYds"] = max(stats["passYds"], num)
            if lbl in ("rec yds", "receiving yards") or ("yd" in lbl and "receiving" in grp):
                stats["recYds"] = max(stats["recYds"], num)
            if lbl in ("rush yds", "rushing yards") or ("yd" in lbl and "rushing" in grp):
                stats["rushYds"] = max(stats["rushYds"], num)

    return stats


def merge_player_stat_blocks(existing, incoming):
    for k in ("pts", "reb", "ast", "tpm", "passYds", "recYds", "rushYds"):
        if incoming.get(k, 0.0) > existing.get(k, 0.0):
            existing[k] = incoming[k]


def fetch_boxscore_players(sport, event_id):
    path = "basketball/nba/summary" if sport == "NBA" else "football/nfl/summary"
    url = f"https://site.api.espn.com/apis/site/v2/sports/{path}?event={event_id}"
    try:
        res = requests.get(url, timeout=12)
        if res.status_code != 200:
            return []
        data = res.json()
        by_player = {}

        for team_block in data.get("boxscore", {}).get("players", []):
            team_name = team_block.get("team", {}).get("displayName", "Unknown")
            for group in team_block.get("statistics", []):
                grp_name = group.get("name") or group.get("type") or ""
                labels = group.get("labels", [])
                for ath in group.get("athletes", []):
                    ath_obj = ath.get("athlete", {})
                    name = ath_obj.get("displayName")
                    if not name:
                        continue
                    pid = f"{event_id}_{ath_obj.get('id', name)}"
                    parsed = parse_athlete_stats(grp_name, labels, ath.get("stats", []), sport)
                    if pid not in by_player:
                        by_player[pid] = {
                            "id": pid,
                            "name": name,
                            "team": team_name,
                            "position": ath_obj.get("position", {}).get("abbreviation", ""),
                            "pts": 0.0,
                            "reb": 0.0,
                            "ast": 0.0,
                            "tpm": 0.0,
                            "passYds": 0.0,
                            "recYds": 0.0,
                            "rushYds": 0.0,
                        }
                    merge_player_stat_blocks(by_player[pid], parsed)

        return list(by_player.values())
    except Exception:
        return []


def parse_start_epoch(event):
    date_str = event.get("date")
    if not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def american_to_prob(ml):
    if not isinstance(ml, (int, float)) or ml == 0:
        return None
    return (-ml / (-ml + 100.0)) if ml < 0 else (100.0 / (ml + 100.0))


def extract_team_metrics(competitor, headlines, sport):
    team_obj = competitor.get("team", {})
    name = team_obj.get("displayName", "Unknown")
    win_pct = 0.50
    for rec in competitor.get("records", []):
        if rec.get("type") == "total" and rec.get("summary"):
            parts = rec["summary"].split("-")
            if len(parts) == 2:
                try:
                    w, l = float(parts[0]), float(parts[1])
                    if w + l > 0:
                        win_pct = w / (w + l)
                except ValueError:
                    pass

    # Extract real team scoring/points-allowed if exposed in ESPN competitor statistics
    pts_for_pg = None
    pts_against_pg = None
    for st in competitor.get("statistics", []):
        st_name = str(st.get("name") or "").lower()
        val = st.get("displayValue") or st.get("value")
        try:
            num = float(str(val).split()[0])
        except (TypeError, ValueError):
            continue
        if "pointsfor" in st_name or "avgpoints" in st_name:
            pts_for_pg = num
        elif "pointsagainst" in st_name or "oppavgpoints" in st_name:
            pts_against_pg = num

    form_index = (win_pct - 0.50) * 20.0
    baseline_def = 112.0 if sport == "NBA" else 22.5
    if pts_against_pg is not None:
        def_rating = pts_against_pg if sport == "NFL" else (pts_against_pg * 1.12)
    else:
        def_rating = baseline_def - (form_index * (0.35 if sport == "NBA" else 0.12))

    # Rest / schedule fatigue adjustment when restDays is present
    rest_days = competitor.get("restDays")
    rest_adj = 0.0
    if isinstance(rest_days, (int, float)):
        if rest_days == 0:
            rest_adj = -0.5
        elif rest_days >= 2:
            rest_adj = 0.25

    sig = score_text_signals(name, headlines)
    return {
        "name": name,
        "win_pct": round(win_pct, 3),
        "form_index": round(form_index, 2),
        "def_rating": round(def_rating, 2),
        "pts_for_pg": pts_for_pg,
        "pts_against_pg": pts_against_pg,
        "rest_adj": rest_adj,
        "injury_penalty": sig["injury_penalty"],
        "sentiment_score": sig["sentiment_score"],
        "notes": sig["notes"],
    }


def calculate_edge(home_m, away_m, raw_h, raw_a, weights, sport):
    if raw_h and raw_a and (raw_h + raw_a) > 0:
        fair_home = raw_h / (raw_h + raw_a)
    elif raw_h:
        fair_home = raw_h
    else:
        fair_home = 0.50

    def_scale = weights["def_weight"] if sport == "NBA" else (weights["def_weight"] * 2.2)
    logit_shift = (
        (away_m["def_rating"] - home_m["def_rating"]) * def_scale
        + (home_m["form_index"] - away_m["form_index"]) * weights["form_weight"]
        + (home_m["rest_adj"] - away_m["rest_adj"]) * weights["rest_weight"]
        + (away_m["injury_penalty"] - home_m["injury_penalty"]) * weights["injury_weight"]
        + (home_m["sentiment_score"] - away_m["sentiment_score"]) * weights["sentiment_weight"]
        + weights["home_court"]
    )
    model_home = max(0.05, min(0.95, 1.0 / (1.0 + math.exp(-logit_shift * 4.0))))
    edge_pct = round((model_home - fair_home) * 100.0, 2)
    q_kelly = max(0.0, round(((model_home - (1.0 - model_home)) / 1.0) * 25.0, 2))
    return {
        "model_prob_home": round(model_home * 100.0, 1),
        "fair_market_prob_home": round(fair_home * 100.0, 1),
        "edge_pct": edge_pct,
        "quarter_kelly_stake_pct": q_kelly,
    }


def assign_tier(edge_pct, model_prob, note_count):
    if edge_pct >= 5.5 and model_prob >= 60.0 and note_count >= 1:
        return "Steady (Core)"
    if edge_pct >= 3.0 and model_prob >= 54.0:
        return "Small (Conservative)"
    if edge_pct >= 7.5:
        return "Deeper (High Upside)"
    return "Pass"


def main():
    state = load_state()
    existing_games = load_previous_games()
    headlines = fetch_headlines(NEWS_AND_SOCIAL_FEEDS)

    completed_outcomes = {}
    plays = []
    pregame_alerts = []
    now_ts = time.time()

    for sport, url in SCOREBOARD_URLS.items():
        try:
            events = requests.get(url, timeout=15).json().get("events", [])
        except Exception:
            continue

        for ev in events:
            ev_id = str(ev.get("id", ""))
            comp = (ev.get("competitions") or [{}])[0]
            competitors = comp.get("competitors") or []
            if len(competitors) < 2:
                continue

            home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
            away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
            home_m = extract_team_metrics(home, headlines, sport)
            away_m = extract_team_metrics(away, headlines, sport)
            matchup = f"{away_m['name']} @ {home_m['name']}"

            status_type = comp.get("status", {}).get("type", {})
            state_name = status_type.get("state", "pre")
            is_final = bool(status_type.get("completed")) or status_type.get("name") == "STATUS_FINAL"
            is_live = state_name == "in" and not is_final

            start_ts = parse_start_epoch(ev)
            sec_to_start = int(start_ts - now_ts) if start_ts else None
            if state_name == "pre" and sec_to_start is not None and 0 <= sec_to_start <= PREGAME_WINDOW_SEC:
                pregame_alerts.append(f"{matchup} ({sec_to_start}s)")

            if is_final:
                try:
                    hs, as_ = float(home.get("score", 0)), float(away.get("score", 0))
                    completed_outcomes[ev_id] = 1.0 if hs > as_ else 0.0
                    completed_outcomes[matchup] = 1.0 if hs > as_ else 0.0
                except ValueError:
                    pass

            if is_live or is_final:
                fresh_players = fetch_boxscore_players(sport, ev_id)
                prev_players = existing_games.get(ev_id, {}).get("players", [])
                players = fresh_players if fresh_players else prev_players
                existing_games[ev_id] = {
                    "gameId": ev_id,
                    "sport": sport,
                    "matchup": matchup,
                    "phase": "FINAL" if is_final else "LIVE",
                    "statusText": status_type.get("shortDetail", "In Progress" if is_live else "Final"),
                    "updatedAt": datetime.now(timezone.utc).isoformat(),
                    "players": players,
                }

            odds = (comp.get("odds") or [{}])[0]
            raw_h = american_to_prob(odds.get("homeTeamOdds", {}).get("moneyLine"))
            raw_a = american_to_prob(odds.get("awayTeamOdds", {}).get("moneyLine"))
            calc = calculate_edge(home_m, away_m, raw_h, raw_a, state["weights"], sport)
            notes = home_m["notes"] + away_m["notes"]
            tier = assign_tier(calc["edge_pct"], calc["model_prob_home"], len(notes))

            plays.append({
                "gameId": ev_id,
                "sport": sport,
                "matchup": matchup,
                "phase": "FINAL" if is_final else ("LIVE" if is_live else "PRE"),
                "status": status_type.get("shortDetail", "Scheduled"),
                "sec_to_start": sec_to_start,
                "model_home_win_pct": calc["model_prob_home"],
                "fair_market_home_win_pct": calc["fair_market_prob_home"],
                "edge_pct": calc["edge_pct"],
                "quarter_kelly_stake_pct": calc["quarter_kelly_stake_pct"],
                "tier": tier,
                "home_def_rating": home_m["def_rating"],
                "away_def_rating": away_m["def_rating"],
                "home_injury_penalty": home_m["injury_penalty"],
                "away_injury_penalty": away_m["injury_penalty"],
                "research_headlines": notes[:4],
            })

            # Keep latest pre-game/live market snapshot as closing proxy until game starts
            existing_entry = next((h for h in state["history"] if h.get("gameId") == ev_id and ev_id), None)
            if existing_entry:
                if state_name == "pre":
                    existing_entry["model_prob_home"] = calc["model_prob_home"]
                    existing_entry["closing_market_home_pct"] = calc["fair_market_prob_home"]
                    existing_entry["edge_pct"] = calc["edge_pct"]
            else:
                state["history"].append({
                    "gameId": ev_id,
                    "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "matchup": matchup,
                    "model_prob_home": calc["model_prob_home"],
                    "closing_market_home_pct": calc["fair_market_prob_home"],
                    "edge_pct": calc["edge_pct"],
                    "settled": False,
                })

    settled_now = 0
    for item in state["history"]:
        if item.get("settled"):
            continue
        actual = completed_outcomes.get(item.get("gameId"))
        if actual is None:
            actual = completed_outcomes.get(item.get("matchup"))
        if actual is None:
            continue

        pred = item["model_prob_home"] / 100.0
        err = actual - pred
        brier = (pred - actual) ** 2
        item["settled"] = True
        item["actual_home_win"] = actual
        item["error"] = round(err, 4)
        item["brier"] = round(brier, 4)
        settled_now += 1

        step = 0.002 * err
        state["weights"]["home_court"] = round(max(0.0, min(0.06, state["weights"]["home_court"] + step)), 5)
        state["weights"]["def_weight"] = round(max(0.005, min(0.04, state["weights"]["def_weight"] + abs(step) * 0.25)), 5)

    settled_items = [h for h in state["history"] if h.get("settled")]
    rolling_brier = round(sum(h.get("brier", 0.25) for h in settled_items[-30:]) / len(settled_items[-30:]), 4) if settled_items else None
    rolling_mae = round(sum(abs(h.get("error", 0.0)) for h in settled_items[-30:]) / len(settled_items[-30:]), 4) if settled_items else None

    if settled_now > 0:
        lesson = f"Settled {settled_now} game(s) · 30-game MAE={rolling_mae} · Brier={rolling_brier}."
        state["peer_lessons"] = (state["peer_lessons"] + [lesson])[-10:]

    state["history"] = state["history"][-250:]
    save_state(state)

    tracked_list = sorted(
        existing_games.values(),
        key=lambda g: (0 if g.get("phase") == "LIVE" else 1, g.get("updatedAt", "")),
    )

    report = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "pregame_window_matches": pregame_alerts,
        "research_items_scanned": len(headlines),
        "calibration": {
            "settled_games": len(settled_items),
            "rolling_30g_mae": rolling_mae,
            "rolling_30g_brier": rolling_brier,
        },
        "active_weights": state["weights"],
        "peer_lessons": state["peer_lessons"][-5:],
        "total_games": len(plays),
        "plays": sorted(plays, key=lambda x: x["edge_pct"], reverse=True),
        "tracked_games": tracked_list,
    }

    with open(LIVE_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print(f"Updated {LIVE_DATA_FILE} ({len(plays)} plays, {len(tracked_list)} tracked games).")


if __name__ == "__main__":
    main()
