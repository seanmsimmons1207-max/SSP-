import json
import math
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import requests

STATE_FILE = "learning_state.json"
LIVE_DATA_FILE = "live_edges.json"
PREGAME_WINDOW_SEC = 5 * 60
LOCAL_TZ = ZoneInfo("America/Chicago")

DEFAULT_PROP_LINES = {
    "pts": 20.0,
    "reb": 6.0,
    "ast": 5.0,
    "tpm": 2.5,
    "passYds": 240.0,
    "recYds": 65.0,
    "rushYds": 70.0,
}

NEWS_AND_SOCIAL_FEEDS = {
    "espn_nba_rss": "https://www.espn.com/espn/rss/nba/news",
    "espn_nfl_rss": "https://www.espn.com/espn/rss/nfl/news",
    "reddit_nba_rss": "https://www.reddit.com/r/nba/.rss",
    "reddit_nfl_rss": "https://www.reddit.com/r/nfl/.rss",
}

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
            weights = data.setdefault("weights", {})
            for k, v in default_weights.items():
                weights.setdefault(k, v)
            data.setdefault("peer_lessons", [])
            data.setdefault("history", [])
            data.setdefault("prop_hit_log", [])
            data.setdefault("settled_prop_game_ids", [])
            return data
    return {
        "weights": default_weights,
        "peer_lessons": [
            "Check late scratch/questionable tags inside the 5-minute pre-game window.",
            "Compare opening vs. closing implied probabilities to measure true CLV.",
            "Tune weights from Brier error rather than short-term streaks.",
        ],
        "history": [],
        "prop_hit_log": [],
        "settled_prop_game_ids": [],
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
                    str(g["gameId"]): g
                    for g in data.get("tracked_games", [])
                    if g.get("gameId")
                }
        except Exception:
            return {}
    return {}


def fetch_headlines(feed_map, limit_per_feed=12):
    headers = {"User-Agent": "SSP-OddsBot-v6/1.0"}
    headlines = []
    seen = set()
    health = {}

    for name, url in feed_map.items():
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            count = 0
            for item in root.findall(".//item")[:limit_per_feed]:
                title = (item.findtext("title") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                if title:
                    count += 1
                    if title not in seen:
                        seen.add(title)
                        headlines.append({"title": title, "published": pub, "feed": name})
            health[name] = {"ok": True, "items": count}
        except Exception as exc:
            health[name] = {"ok": False, "error": str(exc)[:120]}

    return headlines, health


def fetch_scoreboard_for_date(base_url, yyyymmdd):
    """Fetches events for the exact YYYYMMDD slate date, falling back to default if needed."""
    res = requests.get(f"{base_url}?dates={yyyymmdd}", timeout=15)
    res.raise_for_status()
    events = res.json().get("events", [])
    if events:
        return events
    fallback = requests.get(base_url, timeout=15)
    fallback.raise_for_status()
    return fallback.json().get("events", [])


def fetch_team_profile(sport, team_id):
    profile = {"roster": [], "pts_for": None, "pts_against": None}
    if not team_id:
        return profile

    base = "basketball/nba/teams" if sport == "NBA" else "football/nfl/teams"
    try:
        r_team = requests.get(
            f"https://site.api.espn.com/apis/site/v2/sports/{base}/{team_id}?enable=roster",
            timeout=10,
        )
        if r_team.status_code == 200:
            t_obj = r_team.json().get("team", {})
            profile["roster"] = [
                (ath.get("displayName") or ath.get("fullName") or "").strip()
                for ath in t_obj.get("athletes", [])
                if (ath.get("displayName") or ath.get("fullName"))
            ]
    except Exception:
        pass

    try:
        r_stats = requests.get(
            f"https://site.api.espn.com/apis/site/v2/sports/{base}/{team_id}/statistics",
            timeout=10,
        )
        if r_stats.status_code == 200:
            cats = r_stats.json().get("results", {}).get("stats", {}).get("categories", [])
            for cat in cats:
                for st in cat.get("stats", []):
                    st_name = str(st.get("name") or "").lower()
                    val = st.get("value")
                    try:
                        num = float(val)
                    except (TypeError, ValueError):
                        continue
                    if st_name in ("avgpoints", "pointsfor", "teamscore"):
                        profile["pts_for"] = num
                    elif st_name in ("oppavgpoints", "pointsagainst", "oppteamscore"):
                        profile["pts_against"] = num
    except Exception:
        pass

    return profile


def score_signals(team_name, roster_names, headlines):
    words = [w.lower() for w in team_name.split() if len(w) > 3]
    hard_out_terms = [
        "ruled out", "out for", "season-ending", "torn", "surgery",
        "suspended", "will not play", "dnp", "inactive", "benched"
    ]
    soft_doubt_terms = [
        "doubtful", "questionable", "day-to-day", "ankle",
        "hamstring", "knee", "concussion", "illness", "injury"
    ]
    boost_terms = ["cleared", "probable", "active", "returns", "upgraded", "starting", "full participant"]

    injury_penalty = 0.0
    sentiment_delta = 0.0
    notes = []
    flagged_players = []

    for h in headlines:
        title = h["title"]
        low = title.lower()
        team_match = any(k in low for k in words)
        matched_roster = [
            p_name for p_name in roster_names
            if len(p_name) > 4 and p_name.lower() in low
        ]

        if team_match or matched_roster:
            notes.append(title)
            player_mult = 1.35 if matched_roster else 1.0
            if matched_roster:
                flagged_players.extend(matched_roster[:2])

            if any(t in low for t in hard_out_terms):
                injury_penalty += 0.035 * player_mult
                sentiment_delta -= 0.5 * player_mult
            elif any(t in low for t in soft_doubt_terms):
                injury_penalty += 0.015 * player_mult
                sentiment_delta -= 0.25 * player_mult
            if any(t in low for t in boost_terms):
                injury_penalty = max(0.0, injury_penalty - 0.020 * player_mult)
                sentiment_delta += 0.3 * player_mult

    return {
        "injury_penalty": min(0.16, round(injury_penalty, 4)),
        "sentiment_score": round(max(-2.5, min(2.5, sentiment_delta)), 3),
        "notes": notes[:3],
        "flagged_players": list(dict.fromkeys(flagged_players))[:4],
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
            if lbl in ("yds", "pass yds", "passing yards") or ("yd" in lbl and "pass" in grp):
                if "pass" in grp or "pass" in lbl:
                    stats["passYds"] = max(stats["passYds"], num)
            if lbl in ("rec yds", "receiving yards") or ("yd" in lbl and "rec" in grp):
                stats["recYds"] = max(stats["recYds"], num)
            if lbl in ("rush yds", "rushing yards") or ("yd" in lbl and "rush" in grp):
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


def extract_team_metrics(competitor, headlines, sport, profile_cache):
    team_obj = competitor.get("team", {})
    team_id = str(team_obj.get("id") or "")
    name = team_obj.get("displayName", "Unknown")

    cache_key = f"{sport}:{team_id}"
    if team_id and cache_key not in profile_cache:
        profile_cache[cache_key] = fetch_team_profile(sport, team_id)
    prof = profile_cache.get(cache_key, {"roster": [], "pts_for": None, "pts_against": None})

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

    pts_for = prof.get("pts_for")
    pts_against = prof.get("pts_against")
    for st in competitor.get("statistics", []):
        st_name = str(st.get("name") or "").lower()
        val = st.get("displayValue") or st.get("value")
        try:
            num = float(str(val).split()[0])
        except (TypeError, ValueError):
            continue
        if pts_for is None and ("pointsfor" in st_name or "avgpoints" in st_name):
            pts_for = num
        elif pts_against is None and ("pointsagainst" in st_name or "oppavgpoints" in st_name):
            pts_against = num

    form_index = (win_pct - 0.50) * 20.0
    baseline_def = 112.0 if sport == "NBA" else 22.5
    if pts_against is not None:
        def_rating = pts_against if sport == "NFL" else (pts_against * 1.12)
    else:
        def_rating = baseline_def - (form_index * (0.35 if sport == "NBA" else 0.12))

    rest_days = competitor.get("restDays")
    rest_adj = 0.0
    if isinstance(rest_days, (int, float)):
        if rest_days == 0:
            rest_adj = -0.5
        elif rest_days >= 2:
            rest_adj = 0.25

    sig = score_signals(name, prof.get("roster", []), headlines)
    return {
        "name": name,
        "win_pct": round(win_pct, 3),
        "form_index": round(form_index, 2),
        "def_rating": round(def_rating, 2),
        "pts_for": pts_for,
        "pts_against": pts_against,
        "rest_adj": rest_adj,
        "injury_penalty": sig["injury_penalty"],
        "sentiment_score": sig["sentiment_score"],
        "notes": sig["notes"],
        "flagged_players": sig["flagged_players"],
    }


def estimate_game_progress(status_type, sport):
    state_name = status_type.get("state", "pre")
    if state_name == "post" or status_type.get("completed"):
        return 1.0
    if state_name != "in":
        return 0.0

    period = int(status_type.get("period") or 1)
    total_periods = 4
    clock_str = str(status_type.get("clock") or "")
    try:
        sec_rem = float(clock_str)
    except ValueError:
        sec_rem = 0.0

    period_len_sec = 720.0 if sport == "NBA" else 900.0
    period_frac = max(0.0, min(1.0, (period_len_sec - sec_rem) / period_len_sec))
    progress = ((max(1, period) - 1) + period_frac) / total_periods
    return round(max(0.05, min(0.98, progress)), 3)


def calculate_edge(home_m, away_m, raw_h, raw_a, weights, sport):
    if raw_h and raw_a and (raw_h + raw_a) > 0:
        fair_home = raw_h / (raw_h + raw_a)
    elif raw_h:
        fair_home = raw_h
    else:
        fair_home = 0.50

    def_scale = weights["def_weight"] if sport == "NBA" else (weights["def_weight"] * 2.2)
    def_signal = (away_m["def_rating"] - home_m["def_rating"]) * def_scale
    form_signal = (home_m["form_index"] - away_m["form_index"]) * weights["form_weight"]
    rest_signal = (home_m["rest_adj"] - away_m["rest_adj"]) * weights["rest_weight"]
    inj_signal = (away_m["injury_penalty"] - home_m["injury_penalty"]) * weights["injury_weight"]
    sent_signal = (home_m["sentiment_score"] - away_m["sentiment_score"]) * weights["sentiment_weight"]

    logit_shift = def_signal + form_signal + rest_signal + inj_signal + sent_signal + weights["home_court"]
    model_home = max(0.05, min(0.95, 1.0 / (1.0 + math.exp(-logit_shift * 4.0))))
    edge_pct = round((model_home - fair_home) * 100.0, 2)
    q_kelly = max(0.0, round(((model_home - (1.0 - model_home)) / 1.0) * 25.0, 2))

    return {
        "model_prob_home": round(model_home * 100.0, 1),
        "fair_market_prob_home": round(fair_home * 100.0, 1),
        "edge_pct": edge_pct,
        "quarter_kelly_stake_pct": q_kelly,
        "signals": {
            "def": round(def_signal, 4),
            "form": round(form_signal, 4),
            "rest": round(rest_signal, 4),
            "injury": round(inj_signal, 4),
            "sentiment": round(sent_signal, 4),
        },
    }


def assign_tier(edge_pct, model_prob, note_count):
    if edge_pct >= 5.5 and model_prob >= 60.0 and note_count >= 1:
        return "Steady (Core)"
    if edge_pct >= 3.0 and model_prob >= 54.0:
        return "Small (Conservative)"
    if edge_pct >= 7.5:
        return "Deeper (High Upside)"
    return "Pass"


def record_settled_props(game_id, sport, matchup, tier, players, state):
    settled_ids = set(state.get("settled_prop_game_ids", []))
    if game_id in settled_ids or not players:
        return

    stat_keys = ["pts", "reb", "ast", "tpm"] if sport == "NBA" else ["passYds", "recYds", "rushYds"]
    new_entries = []

    for p in players:
        total_activity = sum(float(p.get(k, 0.0)) for k in stat_keys)
        if total_activity <= 0:
            continue
        for k in stat_keys:
            line = DEFAULT_PROP_LINES.get(k, 10.0)
            actual = float(p.get(k, 0.0))
            new_entries.append({
                "gameId": game_id,
                "sport": sport,
                "matchup": matchup,
                "tier": tier,
                "player": p.get("name"),
                "stat": k,
                "line": line,
                "actual": actual,
                "hit": actual >= line,
            })

    if new_entries:
        state["prop_hit_log"] = (state.get("prop_hit_log", []) + new_entries)[-600:]
        settled_ids.add(game_id)
        state["settled_prop_game_ids"] = list(settled_ids)[-300:]


def summarize_prop_breakdowns(prop_log):
    by_stat = {}
    by_tier = {}
    for item in prop_log:
        st = item.get("stat", "unknown")
        tr = item.get("tier", "Pass")
        hit = 1 if item.get("hit") else 0

        s_rec = by_stat.setdefault(st, {"hits": 0, "total": 0})
        s_rec["hits"] += hit
        s_rec["total"] += 1

        t_rec = by_tier.setdefault(tr, {"hits": 0, "total": 0})
        t_rec["hits"] += hit
        t_rec["total"] += 1

    for bucket in (by_stat, by_tier):
        for _, rec in bucket.items():
            rec["hit_rate_pct"] = round((rec["hits"] / rec["total"]) * 100.0, 1) if rec["total"] else 0.0

    return {"by_stat": by_stat, "by_tier": by_tier}


def main():
    state = load_state()
    existing_games = load_previous_games()
    headlines, feed_health = fetch_headlines(NEWS_AND_SOCIAL_FEEDS)

    now_local = datetime.now(LOCAL_TZ)
    slate_date_str = now_local.strftime("%Y%m%d")
    slate_iso_date = now_local.strftime("%Y-%m-%d")

    profile_cache = {}
    completed_outcomes = {}
    plays = []
    pregame_alerts = []
    scoreboard_health = {}
    now_ts = time.time()

    for sport, url in SCOREBOARD_URLS.items():
        try:
            events = fetch_scoreboard_for_date(url, slate_date_str)
            scoreboard_health[sport] = {"ok": True, "events": len(events), "slate_date": slate_iso_date}
        except Exception as exc:
            scoreboard_health[sport] = {"ok": False, "error": str(exc)[:120]}
            continue

        for ev in events:
            ev_id = str(ev.get("id", ""))
            comp = (ev.get("competitions") or [{}])[0]
            competitors = comp.get("competitors") or []
            if len(competitors) < 2:
                continue

            home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
            away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
            home_m = extract_team_metrics(home, headlines, sport, profile_cache)
            away_m = extract_team_metrics(away, headlines, sport, profile_cache)
            matchup = f"{away_m['name']} @ {home_m['name']}"

            status_type = comp.get("status", {}).get("type", {})
            state_name = status_type.get("state", "pre")
            is_final = bool(status_type.get("completed")) or status_type.get("name") == "STATUS_FINAL"
            is_live = state_name == "in" and not is_final
            progress = estimate_game_progress(status_type, sport)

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

            odds = (comp.get("odds") or [{}])[0]
            raw_h = american_to_prob(odds.get("homeTeamOdds", {}).get("moneyLine"))
            raw_a = american_to_prob(odds.get("awayTeamOdds", {}).get("moneyLine"))
            calc = calculate_edge(home_m, away_m, raw_h, raw_a, state["weights"], sport)
            notes = home_m["notes"] + away_m["notes"]
            flagged = home_m["flagged_players"] + away_m["flagged_players"]
            tier = assign_tier(calc["edge_pct"], calc["model_prob_home"], len(notes))

            players = existing_games.get(ev_id, {}).get("players", [])
            if is_live or is_final:
                fresh_players = fetch_boxscore_players(sport, ev_id)
                if fresh_players:
                    players = fresh_players

            # Keep every game on that day in tracked_games (PRE, LIVE, or FINAL)
            existing_games[ev_id] = {
                "gameId": ev_id,
                "slateDate": slate_iso_date,
                "sport": sport,
                "matchup": matchup,
                "tier": tier,
                "phase": "FINAL" if is_final else ("LIVE" if is_live else "PRE"),
                "progress": progress,
                "statusText": status_type.get("shortDetail", "Scheduled"),
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "players": players,
            }
            if is_final:
                record_settled_props(ev_id, sport, matchup, tier, players, state)

            plays.append({
                "gameId": ev_id,
                "slateDate": slate_iso_date,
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
                "flagged_players": flagged[:4],
                "research_headlines": notes[:4],
            })

            existing_entry = next((h for h in state["history"] if h.get("gameId") == ev_id and ev_id), None)
            if existing_entry:
                existing_entry.setdefault("opening_model_home_pct", calc["model_prob_home"])
                existing_entry.setdefault("opening_market_home_pct", calc["fair_market_prob_home"])
                if state_name == "pre":
                    existing_entry["model_prob_home"] = calc["model_prob_home"]
                    existing_entry["closing_market_home_pct"] = calc["fair_market_prob_home"]
                    existing_entry["edge_pct"] = calc["edge_pct"]
                    existing_entry["signals"] = calc["signals"]
            else:
                state["history"].append({
                    "gameId": ev_id,
                    "date": slate_iso_date,
                    "matchup": matchup,
                    "opening_model_home_pct": calc["model_prob_home"],
                    "opening_market_home_pct": calc["fair_market_prob_home"],
                    "model_prob_home": calc["model_prob_home"],
                    "closing_market_home_pct": calc["fair_market_prob_home"],
                    "edge_pct": calc["edge_pct"],
                    "signals": calc["signals"],
                    "settled": False,
                })

    settled_now = 0
    w = state["weights"]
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
        close_mkt = (item.get("closing_market_home_pct", 50.0)) / 100.0
        clv_edge = round((pred - close_mkt) * 100.0, 2)

        item["settled"] = True
        item["actual_home_win"] = actual
        item["error"] = round(err, 4)
        item["brier"] = round(brier, 4)
        item["clv_edge_pct"] = clv_edge
        settled_now += 1

        lr = 0.0025
        w["home_court"] = round(max(0.0, min(0.06, w["home_court"] + lr * err)), 5)
        w["def_weight"] = round(max(0.005, min(0.04, w["def_weight"] + lr * abs(err) * 0.4)), 5)
        w["form_weight"] = round(max(0.003, min(0.03, w["form_weight"] + lr * abs(err) * 0.25)), 5)
        w["rest_weight"] = round(max(0.005, min(0.04, w["rest_weight"] + lr * abs(err) * 0.25)), 5)
        w["injury_weight"] = round(max(0.50, min(2.00, w["injury_weight"] + (0.015 * err if abs(err) > 0.25 else 0.0))), 4)

    settled_items = [h for h in state["history"] if h.get("settled")]
    rolling_brier = round(sum(h.get("brier", 0.25) for h in settled_items[-30:]) / len(settled_items[-30:]), 4) if settled_items else None
    rolling_mae = round(sum(abs(h.get("error", 0.0)) for h in settled_items[-30:]) / len(settled_items[-30:]), 4) if settled_items else None
    avg_clv = round(sum(h.get("clv_edge_pct", 0.0) for h in settled_items[-30:]) / len(settled_items[-30:]), 2) if settled_items else None

    prop_log = state.get("prop_hit_log", [])
    prop_hit_rate = round((sum(1 for x in prop_log if x.get("hit")) / len(prop_log)) * 100.0, 1) if prop_log else None
    prop_breakdowns = summarize_prop_breakdowns(prop_log)

    if settled_now > 0:
        prop_part = f" · Prop Hit Rate={prop_hit_rate}%" if prop_hit_rate is not None else ""
        clv_part = f" · 30G CLV={avg_clv:+}%" if avg_clv is not None else ""
        lesson = f"Settled {settled_now} game(s) · 30G MAE={rolling_mae} · Brier={rolling_brier}{clv_part}{prop_part}."
        state["peer_lessons"] = (state["peer_lessons"] + [lesson])[-10:]

    state["history"] = state["history"][-250:]
    save_state(state)

    # Filter tracked games to today's slate + any active/final games
    today_games = [
        g for g in existing_games.values()
        if g.get("slateDate") == slate_iso_date or g.get("phase") in ("LIVE", "FINAL")
    ]
    tracked_list = sorted(
        today_games,
        key=lambda g: (0 if g.get("phase") == "LIVE" else (1 if g.get("phase") == "PRE" else 2), g.get("updatedAt", "")),
    )

    report = {
        "slate_date": slate_iso_date,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "pregame_window_matches": pregame_alerts,
        "research_items_scanned": len(headlines),
        "source_health": {
            "scoreboards": scoreboard_health,
            "feeds": feed_health,
        },
        "calibration": {
            "settled_games": len(settled_items),
            "rolling_30g_mae": rolling_mae,
            "rolling_30g_brier": rolling_brier,
            "rolling_30g_clv_pct": avg_clv,
            "settled_props_tracked": len(prop_log),
            "overall_prop_hit_rate_pct": prop_hit_rate,
            "by_stat": prop_breakdowns["by_stat"],
            "by_tier": prop_breakdowns["by_tier"],
        },
        "active_weights": state["weights"],
        "peer_lessons": state["peer_lessons"][-5:],
        "total_games": len(plays),
        "plays": sorted(plays, key=lambda x: x["edge_pct"], reverse=True),
        "tracked_games": tracked_list,
    }

    with open(LIVE_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print(f"Updated {LIVE_DATA_FILE} for {slate_iso_date} ({len(plays)} plays, {len(tracked_list)} tracked games).")


if __name__ == "__main__":
    main()
