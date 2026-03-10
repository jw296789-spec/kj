from flask import Flask, jsonify, request, send_from_directory, Response, stream_with_context
from flask_cors import CORS
import os
import asyncio
import traceback
import anthropic
from crawl4ai import AsyncWebCrawler
from bs4 import BeautifulSoup
from collections import defaultdict

app = Flask(__name__)
CORS(app)

MAX_MATCHES = 6
anthropic_client = anthropic.Anthropic()


@app.route("/")
def index():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")


# -------------------------------------------------------
# DIVISION LIMITS (5v5 format)
# -------------------------------------------------------
DIVISION_LIMITS = {
    "Kyber":     {"front_squads": 8, "back_squads": 3, "back_fleets": 3, "total": 14},
    "Aurodium":  {"front_squads": 6, "back_squads": 3, "back_fleets": 2, "total": 11},
    "Chromium":  {"front_squads": 5, "back_squads": 2, "back_fleets": 2, "total": 9},
    "Bronzium":  {"front_squads": 4, "back_squads": 1, "back_fleets": 1, "total": 6},
    "Carbonite": {"front_squads": 2, "back_squads": 1, "back_fleets": 1, "total": 4},
}

def infer_division(total_unique_squads):
    if total_unique_squads >= 12:
        return "Kyber"
    elif total_unique_squads >= 9:
        return "Aurodium"
    elif total_unique_squads >= 7:
        return "Chromium"
    elif total_unique_squads >= 5:
        return "Bronzium"
    else:
        return "Carbonite"


# -------------------------------------------------------
# FLEET DETECTION
# -------------------------------------------------------
FLEET_NAMES = {
    "profundity", "finalizer", "endurance", "home one",
    "executrix", "chimaera", "raddus", "negotiator",
    "malevolence", "executor", "leviathan"
}

def is_fleet_squad(name):
    name_lower = name.lower().strip()
    if name_lower in FLEET_NAMES:
        return True
    for fleet in FLEET_NAMES:
        if fleet in name_lower:
            return True
    return False


# -------------------------------------------------------
# SHARED HELPERS
# -------------------------------------------------------
async def get_gac_match_endings(player_id):
    url = f"https://swgoh.gg/p/{player_id}/gac-history/"
    async with AsyncWebCrawler() as crawler:
        result = await crawler.arun(url=url)
    html = getattr(result, "html", "") or result.markdown
    if isinstance(html, (bytes, bytearray)):
        html = html.decode(errors="ignore")
    soup = BeautifulSoup(html, "html.parser")
    tags = soup.select("a.d-block.brighten-on-hover.text-white")
    endings = []
    for tag in tags:
        href = tag.get("href", "")
        part = href.replace(f"/p/{player_id}/gac-history/", "").strip("/")
        endings.append(part)
    return endings[:MAX_MATCHES]


async def get_player_division(player_id):
    url = f"https://swgoh.gg/p/{player_id}/"
    async with AsyncWebCrawler() as crawler:
        result = await crawler.arun(url=url)
    html = getattr(result, "html", "") or result.markdown
    if isinstance(html, (bytes, bytearray)):
        html = html.decode(errors="ignore")
    soup = BeautifulSoup(html, "html.parser")
    tags = soup.select(".fs-2.fw-bold")
    for tag in tags:
        text = tag.get_text(strip=True).lower()
        for div_name in DIVISION_LIMITS:
            if div_name.lower() in text:
                return div_name
    return None


async def get_opponents(player_id):
    url = f"https://swgoh.gg/p/{player_id}/gac-history/"
    async with AsyncWebCrawler() as crawler:
        result = await crawler.arun(url=url)
    html = getattr(result, "html", "") or result.markdown
    if isinstance(html, (bytes, bytearray)):
        html = html.decode(errors="ignore")
    soup = BeautifulSoup(html, "html.parser")
    tags = soup.select(".fs-3.fw-bold.text-overflow-ellipsis")
    opponents = []
    for t in tags:
        name = t.get_text(strip=True)
        if name:
            opponents.append(name)
    return opponents


async def fetch_match_html(player_id, ending):
    url = f"https://swgoh.gg/p/{player_id}/gac-history/{ending}/"
    async with AsyncWebCrawler() as crawler:
        result = await crawler.arun(url=url)
    html = getattr(result, "html", "") or result.markdown
    if isinstance(html, (bytes, bytearray)):
        html = html.decode(errors="ignore")
    return html


def merge_consecutive(lst):
    merged = []
    last = None
    count = 0
    for item in lst:
        if item == last:
            count += 1
        else:
            if last is not None:
                merged.append({"name": last, "count": count})
            last = item
            count = 1
    if last is not None:
        merged.append({"name": last, "count": count})
    return merged


# -------------------------------------------------------
# OFFENSE EXTRACTION
# -------------------------------------------------------
def extract_offense_battles(html):
    soup = BeautifulSoup(html, "html.parser")
    attack_section = soup.find("div", id="battles-attack")
    if not attack_section:
        return [], []

    battle_wrappers = attack_section.select(
        ".paper.mt-2.paper--positive, .paper.mt-2.paper--negative"
    )

    wins_raw = []
    losses_raw = []

    for wrapper in battle_wrappers:
        is_win = "paper--positive" in wrapper.get("class", [])
        attacker_sides = wrapper.select(".gac-counters-battle-summary__side--attacker")
        for side in attacker_sides:
            inner_divs = side.find_all("div", class_=False)
            for d in inner_divs:
                name = d.get_text(strip=True)
                if name:
                    if is_win:
                        wins_raw.append(name)
                    else:
                        losses_raw.append(name)
                    break  # first non-empty classless div = squad name

    return merge_consecutive(wins_raw), merge_consecutive(losses_raw)


# -------------------------------------------------------
# OFFENSE SQUAD EXTRACTION (all battles, win OR loss)
# Uses the explicit attacker-side class to get squad names directly.
# -------------------------------------------------------
def extract_offense_squads(html):
    soup = BeautifulSoup(html, "html.parser")
    attack_section = soup.find("div", id="battles-attack")
    if not attack_section:
        return []

    battle_wrappers = attack_section.select(
        ".paper.mt-2.paper--positive, .paper.mt-2.paper--negative"
    )

    squads = []
    for battle_index, wrapper in enumerate(battle_wrappers):
        is_win = "paper--positive" in wrapper.get("class", [])
        attacker_sides = wrapper.select(
            ".gac-counters-battle-summary__side--attacker"
        )
        for side in attacker_sides:
            inner_divs = side.find_all("div", class_=False)
            for d in inner_divs:
                name = d.get_text(strip=True)
                if name:
                    squads.append({
                        "name":         name,
                        "won":          is_win,
                        "battle_index": battle_index,
                    })
                    break  # first non-empty classless div = squad name

    return squads


# -------------------------------------------------------
# COUNTER PAIR EXTRACTION
# Uses the same parsing logic as extract_offense_battles.
# Each battle wrapper contains a flat list of alternating texts:
#   index 0 = defender squad, index 1 = attacker squad,
#   index 2 = defender squad, index 3 = attacker squad, ...
# We only look at paper--positive (wins) to build:
#   "opponent used ATTACKER to beat DEFENDER"
# -------------------------------------------------------
def extract_counter_pairs(html):
    soup = BeautifulSoup(html, "html.parser")
    attack_section = soup.find("div", id="battles-attack")
    if not attack_section:
        return []

    # Only wins — we want squads they successfully used to beat defenses
    battle_wrappers = attack_section.select(".paper.mt-2.paper--positive")
    print(f"[counters] attack_section found={attack_section is not None}, win_wrappers={len(battle_wrappers)}")
    # If none found, dump the first child classes to see real structure
    if not battle_wrappers:
        first_children = attack_section.find_all(recursive=False)[:3]
        for c in first_children:
            print(f"[counters] child tag={c.name} classes={c.get('class')}")
    pairs = []

    def get_name(side):
        for d in side.find_all("div", class_=False):
            name = d.get_text(strip=True)
            if name:
                return name
        for d in side.find_all("div"):
            name = d.get_text(strip=True)
            if name:
                return name
        return side.get_text(strip=True) or None

    for wrapper in battle_wrappers:
        # Try both --defender and --defense class variants
        attacker_side = wrapper.select_one(".gac-counters-battle-summary__side--attacker")
        defender_side = (
            wrapper.select_one(".gac-counters-battle-summary__side--defender") or
            wrapper.select_one(".gac-counters-battle-summary__side--defense")
        )

        # If neither worked, dump the wrapper classes so we can see the real names
        if not attacker_side or not defender_side:
            sides = wrapper.select("[class*=gac-counters-battle-summary__side]")
            print(f"[counters] MISSING SIDE — found sides: {[s.get('class') for s in sides]}")
            continue

        attacker = get_name(attacker_side)
        defender = get_name(defender_side)
        print(f"[counters] attacker={attacker!r} defender={defender!r}")
        if attacker and defender:
            pairs.append({"attacker": attacker, "defender": defender})

    print(f"[counters] total pairs={len(pairs)}")
    return pairs


# -------------------------------------------------------
# DEFENSE EXTRACTION
# -------------------------------------------------------
def extract_defense_placements(html):
    soup = BeautifulSoup(html, "html.parser")
    defense_section = soup.find("div", id="battles-defense")
    if not defense_section:
        return []

    battle_wrappers = defense_section.select(
        ".paper.mt-2.paper--positive, .paper.mt-2.paper--negative"
    )

    placements = []

    for position, wrapper in enumerate(battle_wrappers):
        is_held = "paper--positive" in wrapper.get("class", [])
        defender_side = wrapper.select_one(
            ".gac-counters-battle-summary__side--defense"
        )
        if not defender_side:
            continue
        inner_divs = defender_side.find_all("div", class_=False)
        texts = [d.get_text(strip=True) for d in inner_divs if d.get_text(strip=True)]
        if texts:
            placements.append({
                "name": texts[0],
                "held": is_held,
                "position": position
            })

    return placements


# -------------------------------------------------------
# ROUTES — OFFENSE
# -------------------------------------------------------
async def scrape_single_match(player_id, ending):
    html = await fetch_match_html(player_id, ending)
    return extract_offense_battles(html)


@app.route("/api/matches", methods=["GET"])
def get_matches():
    player_id = request.args.get("player_id", "").strip()
    if not player_id:
        return jsonify({"error": "No player ID provided"}), 400

    async def run():
        endings = await get_gac_match_endings(player_id)
        opponents = await get_opponents(player_id)
        matches = []
        for i, ending in enumerate(endings):
            matches.append({
                "ending": ending,
                "opponent": opponents[i] if i < len(opponents) else f"Match {i+1}"
            })
        return matches

    try:
        return jsonify({"matches": asyncio.run(run())})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/match", methods=["GET"])
def get_match():
    player_id = request.args.get("player_id", "").strip()
    ending = request.args.get("ending", "").strip()
    if not player_id or not ending:
        return jsonify({"error": "Missing player_id or ending"}), 400

    try:
        wins, losses = asyncio.run(scrape_single_match(player_id, ending))
        return jsonify({"wins": wins, "losses": losses})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/all-matches", methods=["GET"])
def get_all_matches():
    player_id = request.args.get("player_id", "").strip()
    if not player_id:
        return jsonify({"error": "No player ID provided"}), 400

    async def run():
        endings = await get_gac_match_endings(player_id)
        win_totals = defaultdict(int)
        loss_totals = defaultdict(int)
        loss_match_counts = defaultdict(set)

        for match_index, ending in enumerate(endings):
            wins, losses = await scrape_single_match(player_id, ending)
            for entry in wins:
                win_totals[entry["name"]] += entry["count"]
            for entry in losses:
                loss_totals[entry["name"]] += entry["count"]
                loss_match_counts[entry["name"]].add(match_index)

        win_sorted = sorted(
            [{"name": k, "count": v} for k, v in win_totals.items()],
            key=lambda x: x["count"], reverse=True
        )
        loss_sorted = sorted(
            [{"name": k, "count": v, "matches": len(loss_match_counts[k])}
             for k, v in loss_totals.items()],
            key=lambda x: x["count"], reverse=True
        )
        return win_sorted, loss_sorted

    try:
        wins, losses = asyncio.run(run())
        return jsonify({"wins": wins, "losses": losses})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# -------------------------------------------------------
# ROUTES — DEFENSE PREDICTOR
# -------------------------------------------------------
@app.route("/api/defense-prediction", methods=["GET"])
def defense_prediction():
    player_id = request.args.get("player_id", "").strip()
    if not player_id:
        return jsonify({"error": "No player ID provided"}), 400

    async def run():
        endings = await get_gac_match_endings(player_id)

        squad_total     = defaultdict(int)
        squad_held      = defaultdict(int)
        squad_broken    = defaultdict(int)
        squad_match_set = defaultdict(set)
        squad_positions = defaultdict(list)
        squad_recency   = defaultdict(float)

        for match_index, ending in enumerate(endings):
            html = await fetch_match_html(player_id, ending)
            placements = extract_defense_placements(html)
            total_in_match = len(placements)
            recency_weight = max(0.1, 1.0 - (match_index * 0.25))

            for p in placements:
                name = p["name"]
                squad_total[name] += 1
                squad_match_set[name].add(match_index)
                squad_recency[name] += recency_weight
                if p["held"]:
                    squad_held[name] += 1
                else:
                    squad_broken[name] += 1
                norm = p["position"] / (total_in_match - 1) if total_in_match > 1 else 0.5
                squad_positions[name].append(norm)

        all_squads = []
        for squad in squad_total:
            total        = squad_total[squad]
            held         = squad_held.get(squad, 0)
            broken       = squad_broken.get(squad, 0)
            matches_seen = len(squad_match_set[squad])
            hold_rate    = round((held / total) * 100) if total > 0 else 0
            avg_position = sum(squad_positions[squad]) / len(squad_positions[squad])
            fleet        = is_fleet_squad(squad)
            recency_score = squad_recency[squad]

            all_squads.append({
                "name":          squad,
                "total":         total,
                "held":          held,
                "broken":        broken,
                "hold_rate":     hold_rate,
                "matches_seen":  matches_seen,
                "avg_position":  round(avg_position, 2),
                "is_fleet":      fleet,
                "recency_score": round(recency_score, 2),
            })

        all_squads.sort(key=lambda x: (x["recency_score"], x["total"]), reverse=True)

        division = await get_player_division(player_id)
        if not division:
            division = infer_division(len(all_squads))
        limits = DIVISION_LIMITS[division]

        fleets  = [s for s in all_squads if s["is_fleet"]]
        squads  = [s for s in all_squads if not s["is_fleet"]]

        back_fleets = fleets[:limits["back_fleets"]]
        back_fleet_names = {s["name"] for s in back_fleets}

        squads_sorted_by_pos = sorted(squads, key=lambda x: x["avg_position"])
        front_squads = squads_sorted_by_pos[:limits["front_squads"]]
        front_names  = {s["name"] for s in front_squads}

        remaining_squads = [s for s in squads_sorted_by_pos if s["name"] not in front_names]
        back_squads = remaining_squads[:limits["back_squads"]]

        for s in front_squads:
            s["zone"] = "frontline"
            s["zone_label"] = "Front Line"
        for s in back_squads:
            s["zone"] = "backline"
            s["zone_label"] = "Back Line"
        for s in back_fleets:
            s["zone"] = "backline"
            s["zone_label"] = "Back Line (Fleet)"

        return {
            "division":    division,
            "limits":      limits,
            "frontline":   front_squads,
            "back_squads": back_squads,
            "back_fleets": back_fleets,
        }

    try:
        result = asyncio.run(run())
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# -------------------------------------------------------
# ROUTES — OFFENSE PREDICTOR
#
# Scrapes the opponent's battles-attack across recent matches.
# Tracks ALL squads they deployed on offense (wins + losses).
# Ranks by recency-weighted frequency and win rate.
# -------------------------------------------------------
@app.route("/api/offense-prediction", methods=["GET"])
def offense_prediction():
    player_id = request.args.get("player_id", "").strip()
    if not player_id:
        return jsonify({"error": "No player ID provided"}), 400

    async def run():
        endings = await get_gac_match_endings(player_id)

        squad_total     = defaultdict(int)
        squad_wins      = defaultdict(int)
        squad_losses    = defaultdict(int)
        squad_match_set = defaultdict(set)
        squad_recency   = defaultdict(float)
        squad_positions = defaultdict(list)  # battle_index within match (early = first attack)

        for match_index, ending in enumerate(endings):
            html = await fetch_match_html(player_id, ending)
            squads = extract_offense_squads(html)
            total_in_match = len(squads)
            recency_weight = max(0.1, 1.0 - (match_index * 0.25))

            for s in squads:
                name = s["name"]
                squad_total[name]     += 1
                squad_match_set[name].add(match_index)
                squad_recency[name]   += recency_weight
                if s["won"]:
                    squad_wins[name]  += 1
                else:
                    squad_losses[name] += 1
                # Normalise position within match (0 = attacked first, 1 = last)
                norm = s["battle_index"] / (total_in_match - 1) if total_in_match > 1 else 0.5
                squad_positions[name].append(norm)

        all_squads = []
        for squad in squad_total:
            total        = squad_total[squad]
            wins         = squad_wins.get(squad, 0)
            losses       = squad_losses.get(squad, 0)
            matches_seen = len(squad_match_set[squad])
            win_rate     = round((wins / total) * 100) if total > 0 else 0
            avg_position = sum(squad_positions[squad]) / len(squad_positions[squad])
            fleet        = is_fleet_squad(squad)
            recency_score = squad_recency[squad]

            all_squads.append({
                "name":          squad,
                "total":         total,
                "wins":          wins,
                "losses":        losses,
                "win_rate":      win_rate,
                "matches_seen":  matches_seen,
                "avg_position":  round(avg_position, 2),
                "is_fleet":      fleet,
                "recency_score": round(recency_score, 2),
            })

        # Sort by recency score then total uses
        all_squads.sort(key=lambda x: (x["recency_score"], x["total"]), reverse=True)

        # Split into early attackers (low avg_position = sent first = opener squads)
        # and late attackers (high avg_position = sent last = closer/fleet squads)
        fleets  = [s for s in all_squads if s["is_fleet"]]
        squads  = [s for s in all_squads if not s["is_fleet"]]

        squads_by_pos = sorted(squads, key=lambda x: x["avg_position"])
        mid = max(1, len(squads_by_pos) // 2)
        openers = squads_by_pos[:mid]   # sent early = priority/opener squads
        closers = squads_by_pos[mid:]   # sent later

        # Re-sort each group by recency/frequency for display
        openers.sort(key=lambda x: (x["recency_score"], x["total"]), reverse=True)
        closers.sort(key=lambda x: (x["recency_score"], x["total"]), reverse=True)
        fleets.sort( key=lambda x: (x["recency_score"], x["total"]), reverse=True)

        return {
            "openers": openers,
            "closers": closers,
            "fleets":  fleets,
            "all":     all_squads,
        }

    try:
        result = asyncio.run(run())
        return jsonify(result)
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# -------------------------------------------------------
# ROUTES — SCOUT OPPONENT
#
# Scrapes the opponent's GAC history to build:
#   1. offense_wins  — squads they win with most
#   2. offense_losses — squads they struggle with
#   3. counters — per attacker squad: list of defender squads it beat + count
#      e.g. { attacker: "Executor", beats: [{squad: "Profundity", count: 3}], total: 3 }
# -------------------------------------------------------
@app.route("/api/scout-opponent", methods=["GET"])
def scout_opponent():
    player_id = request.args.get("player_id", "").strip()
    if not player_id:
        return jsonify({"error": "No player ID provided"}), 400

    async def run():
        endings = await get_gac_match_endings(player_id)
        print(f"[scout] player_id={player_id!r}  endings found: {endings}")

        win_totals        = defaultdict(int)
        loss_totals       = defaultdict(int)
        loss_match_counts = defaultdict(set)
        counter_map = defaultdict(lambda: defaultdict(int))

        for match_index, ending in enumerate(endings):
            html = await fetch_match_html(player_id, ending)
            print(f"[scout] match {match_index} ending={ending!r}  html_len={len(html)}")

            wins, losses = extract_offense_battles(html)
            print(f"[scout]   offense wins={len(wins)}  losses={len(losses)}")

            pairs = extract_counter_pairs(html)
            print(f"[scout]   counter pairs={len(pairs)}  sample={pairs[:2]}")

            for entry in wins:
                win_totals[entry["name"]] += entry["count"]
            for entry in losses:
                loss_totals[entry["name"]] += entry["count"]
                loss_match_counts[entry["name"]].add(match_index)
            for pair in pairs:
                counter_map[pair["attacker"]][pair["defender"]] += 1

        win_sorted = sorted(
            [{"name": k, "count": v} for k, v in win_totals.items()],
            key=lambda x: x["count"], reverse=True
        )
        loss_sorted = sorted(
            [{"name": k, "count": v, "matches": len(loss_match_counts[k])}
             for k, v in loss_totals.items()],
            key=lambda x: x["count"], reverse=True
        )

        # Build counters list, sorted by total wins (most dangerous attackers first)
        counters = []
        for attacker, defenders in counter_map.items():
            sorted_defenders = sorted(
                [{"squad": d, "count": c} for d, c in defenders.items()],
                key=lambda x: x["count"], reverse=True
            )
            total_wins = sum(d["count"] for d in sorted_defenders)
            counters.append({
                "attacker": attacker,
                "beats":    sorted_defenders,
                "total":    total_wins,
            })
        counters.sort(key=lambda x: x["total"], reverse=True)

        return {
            "offense_wins":   win_sorted,
            "offense_losses": loss_sorted,
            "counters":       counters,
        }

    try:
        result = asyncio.run(run())
        return jsonify(result)
    except Exception as e:
        traceback.print_exc()   # prints full stack trace to your terminal
        return jsonify({"error": str(e)}), 500


# -------------------------------------------------------
# AI SCOUT SUMMARY (streaming)
# -------------------------------------------------------
# -------------------------------------------------------
# SCOUT SUMMARY — rule-based, no API key needed
# -------------------------------------------------------
@app.route("/api/scout-summary", methods=["POST"])
def scout_summary():
    data     = request.get_json()
    wins     = data.get("offense_wins", [])
    losses   = data.get("offense_losses", [])
    counters = data.get("counters", [])

    sentences = []

    if wins:
        top   = wins[:3]
        names = [w["name"] for w in top]
        if len(names) == 1:
            sentences.append(f"This opponent relies heavily on {names[0]} as their primary offense squad.")
        else:
            sentences.append(f"Offensively they lean on {', '.join(names[:-1])} and {names[-1]} most consistently.")
    else:
        sentences.append("No clear offense pattern found — limited match history available.")

    if counters:
        top_c    = counters[0]
        attacker = top_c["attacker"]
        top_beats = top_c["beats"][:2]
        if top_beats:
            beaten = " and ".join(b["squad"] for b in top_beats)
            total  = top_c["total"]
            sentences.append(
                f"Their most reliable counter is {attacker}, used to beat {beaten} "
                f"({total} time{'s' if total != 1 else ''})."
            )
        if len(counters) > 1:
            others = [c["attacker"] for c in counters[1:3]]
            sentences.append(f"Watch out for {' and '.join(others)} as secondary counter threats.")
    else:
        sentences.append("No counter patterns detected from available matches.")

    if losses:
        weak_names = " and ".join(w["name"] for w in losses[:2])
        sentences.append(
            f"They struggle on offense with {weak_names} — "
            f"consider placing these teams on defense to exploit that weakness."
        )
    else:
        sentences.append("No clear offense weaknesses found — prioritize protecting your strongest squads.")

    return jsonify({"summary": " ".join(sentences)})


@app.route("/api/ai-summary", methods=["POST"])
def ai_summary():
    data = request.get_json()
    wins         = data.get("wins", [])
    losses       = data.get("losses", [])
    label        = data.get("label", "")
    is_aggregate = data.get("is_aggregate", False)

    def fmt_entry(e):
        parts = f"x{e['count']}"
        if e.get('matches'):
            parts += f", {e['matches']} matches"
        return f"{e['name']} ({parts})"

    win_lines  = ", ".join(fmt_entry(w) for w in wins)  or "none"
    loss_lines = ", ".join(fmt_entry(l) for l in losses) or "none"

    if is_aggregate:
        prompt = (
            "You are a Star Wars Galaxy of Heroes GAC expert analyst. "
            "A player's offense data across their last several matches is below. "
            "Write a clear, direct 2-3 sentence tactical summary covering: which squads they rely on most, "
            "which squads keep losing, and one specific actionable improvement. "
            "Speak directly to the player. No fluff.\n\n"
            f"Offense Wins (used more than once): {win_lines}\n"
            f"Offense Losses: {loss_lines}"
        )
    else:
        prompt = (
            "You are a Star Wars Galaxy of Heroes GAC expert analyst. "
            f"Here is a player's offense data for a single match against {label}. "
            "Write a clear, direct 2-3 sentence breakdown: what worked well, what failed, and one specific tip. "
            "Speak directly to the player. No fluff.\n\n"
            f"Offense Wins (used more than once): {win_lines}\n"
            f"Offense Losses: {loss_lines}"
        )

    def generate():
        with anthropic_client.messages.stream(
            model="claude-sonnet-4-20250514",
            max_tokens=300,
            messages=[{"role": "user", "content": prompt}]
        ) as stream:
            for text in stream.text_stream:
                yield text

    return Response(stream_with_context(generate()), mimetype="text/plain")


# -------------------------------------------------------
# UNIFIED ENDPOINT — /api/player
# Returns everything about a player in one request:
#   offense: { wins, losses }
#   defense: { division, limits, frontline, back_squads, back_fleets }
#   counters: [ { attacker, beats, total } ]  — filtered to total >= 2
# Each match page is fetched once and reused across all extractors.
# -------------------------------------------------------
@app.route("/api/player", methods=["GET"])
def get_player():
    player_id = request.args.get("player_id", "").strip()
    if not player_id:
        return jsonify({"error": "No player ID provided"}), 400

    async def run():
        endings     = await get_gac_match_endings(player_id)
        division_scraped = await get_player_division(player_id)

        win_totals        = defaultdict(int)
        loss_totals       = defaultdict(int)
        loss_match_counts = defaultdict(set)
        counter_map       = defaultdict(lambda: defaultdict(int))
        def_total         = defaultdict(int)
        def_held          = defaultdict(int)
        def_match_set     = defaultdict(set)
        def_positions     = defaultdict(list)
        def_recency       = defaultdict(float)
        op_total          = defaultdict(int)
        op_wins           = defaultdict(int)
        op_match_set      = defaultdict(set)
        op_recency        = defaultdict(float)
        op_positions      = defaultdict(list)

        for match_index, ending in enumerate(endings):
            html           = await fetch_match_html(player_id, ending)
            recency_weight = max(0.1, 1.0 - (match_index * 0.25))

            wins, losses = extract_offense_battles(html)
            for e in wins:
                win_totals[e["name"]] += e["count"]
            for e in losses:
                loss_totals[e["name"]] += e["count"]
                loss_match_counts[e["name"]].add(match_index)

            for pair in extract_counter_pairs(html):
                counter_map[pair["attacker"]][pair["defender"]] += 1

            placements     = extract_defense_placements(html)
            total_in_match = len(placements)
            for p in placements:
                name = p["name"]
                def_total[name]     += 1
                def_match_set[name].add(match_index)
                def_recency[name]   += recency_weight
                if p["held"]:
                    def_held[name]  += 1
                norm = p["position"] / (total_in_match - 1) if total_in_match > 1 else 0.5
                def_positions[name].append(norm)

            op_squads      = extract_offense_squads(html)
            print(f"[player] match {match_index}: op_squads={len(op_squads)} sample={[s['name'] for s in op_squads[:2]]}")
            op_in_match    = len(op_squads)
            for s in op_squads:
                name = s["name"]
                op_total[name]     += 1
                op_match_set[name].add(match_index)
                op_recency[name]   += recency_weight
                if s["won"]:
                    op_wins[name]  += 1
                norm = s["battle_index"] / (op_in_match - 1) if op_in_match > 1 else 0.5
                op_positions[name].append(norm)

        win_sorted = sorted(
            [{"name": k, "count": v} for k, v in win_totals.items()],
            key=lambda x: x["count"], reverse=True
        )
        loss_sorted = sorted(
            [{"name": k, "count": v, "matches": len(loss_match_counts[k])}
             for k, v in loss_totals.items()],
            key=lambda x: x["count"], reverse=True
        )

        counters = []
        for attacker, defenders in counter_map.items():
            beats = sorted(
                [{"squad": d, "count": c} for d, c in defenders.items()],
                key=lambda x: x["count"], reverse=True
            )
            total = sum(b["count"] for b in beats)
            if total >= 2:
                counters.append({"attacker": attacker, "beats": beats, "total": total})
        counters.sort(key=lambda x: x["total"], reverse=True)

        all_squads = []
        for squad in def_total:
            total        = def_total[squad]
            held         = def_held.get(squad, 0)
            hold_rate    = round((held / total) * 100) if total > 0 else 0
            matches_seen = len(def_match_set[squad])
            avg_pos      = sum(def_positions[squad]) / len(def_positions[squad])
            recency      = def_recency[squad]
            all_squads.append({
                "name": squad, "total": total, "held": held,
                "hold_rate": hold_rate, "matches_seen": matches_seen,
                "avg_position": round(avg_pos, 2),
                "is_fleet": is_fleet_squad(squad),
                "recency_score": round(recency, 2),
            })
        all_squads.sort(key=lambda x: (x["recency_score"], x["total"]), reverse=True)

        div_key = division_scraped or infer_division(len(all_squads))
        limits  = DIVISION_LIMITS[div_key]
        fleets  = [s for s in all_squads if s["is_fleet"]]
        squads  = [s for s in all_squads if not s["is_fleet"]]
        by_pos  = sorted(squads, key=lambda x: x["avg_position"])
        front   = by_pos[:limits["front_squads"]]
        fn      = {s["name"] for s in front}
        back_sq = [s for s in by_pos if s["name"] not in fn][:limits["back_squads"]]
        back_fl = fleets[:limits["back_fleets"]]

        # ── Build offense prediction (openers/closers/fleets) ──
        op_all = []
        for squad in op_total:
            total        = op_total[squad]
            wins_op      = op_wins.get(squad, 0)
            win_rate     = round((wins_op / total) * 100) if total > 0 else 0
            matches_seen = len(op_match_set[squad])
            pos_list     = op_positions.get(squad, [0.5])
            avg_position = sum(pos_list) / len(pos_list) if pos_list else 0.5
            op_all.append({
                "name":          squad,
                "total":         total,
                "win_rate":      win_rate,
                "matches_seen":  matches_seen,
                "avg_position":  round(avg_position, 2),
                "is_fleet":      is_fleet_squad(squad),
                "recency_score": round(op_recency[squad], 2),
            })
        op_all.sort(key=lambda x: (x["recency_score"], x["total"]), reverse=True)
        op_squads_out = [s for s in op_all if not s["is_fleet"]][:8]
        op_fleets_out = [s for s in op_all if s["is_fleet"]][:8]

        return {
            "offense":  {"wins": win_sorted, "losses": loss_sorted},
            "counters": counters,
            "defense":  {
                "division":    div_key,
                "limits":      limits,
                "frontline":   front,
                "back_squads": back_sq,
                "back_fleets": back_fl,
            },
            "offense_prediction": {
                "squads": op_squads_out,
                "fleets": op_fleets_out,
            },
        }

    try:
        return jsonify(asyncio.run(run()))
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
