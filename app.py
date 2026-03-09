from flask import Flask, jsonify, request, send_from_directory, Response, stream_with_context
from flask_cors import CORS
import os
import asyncio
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
# 4 sections per board: 2 front (squads only) + 1 back squad + 1 back fleet
# Top-left = back fleets, bottom-left = back squads
# Top-right + bottom-right = front squads
#
#   Kyber:     front 8 squads, back 3 squads + 3 fleets  (total 14)
#   Aurodium:  front 6 squads, back 3 squads + 2 fleets  (total 11)
#   Chromium:  front 5 squads, back 2 squads + 2 fleets  (total 9)
#   Bronzium:  front 4 squads, back 1 squad  + 1 fleet   (total 6)
#   Carbonite: front 2 squads, back 1 squad  + 1 fleet   (total 4)
# -------------------------------------------------------

DIVISION_LIMITS = {
    "Kyber":     {"front_squads": 8, "back_squads": 3, "back_fleets": 3, "total": 14},
    "Aurodium":  {"front_squads": 6, "back_squads": 3, "back_fleets": 2, "total": 11},
    "Chromium":  {"front_squads": 5, "back_squads": 2, "back_fleets": 2, "total": 9},
    "Bronzium":  {"front_squads": 4, "back_squads": 1, "back_fleets": 1, "total": 6},
    "Carbonite": {"front_squads": 2, "back_squads": 1, "back_fleets": 1, "total": 4},
}

def infer_division(total_unique_squads):
    """Fallback only — infer division from how many unique squads appear on defense."""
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
# Exact fleet names from the game
# -------------------------------------------------------
FLEET_NAMES = {
    "profundity", "finalizer", "endurance", "home one",
    "executrix", "chimaera", "raddus", "negotiator",
    "malevolence", "executor", "leviathan"
}

def is_fleet_squad(name):
    name_lower = name.lower().strip()
    # Exact match
    if name_lower in FLEET_NAMES:
        return True
    # Partial match for names with suffixes like "Executor Fleet"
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
    """Scrape the player's current GAC division from their profile page."""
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
    return None  # fall back to inference if not found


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
        containers = wrapper.select(
            ".d-flex.col-gap-2.align-items-center.justify-content-md-center.justify-content-lg-start"
        )
        results_here = []
        for c in containers:
            inner_divs = c.find_all("div", class_=False)
            for d in inner_divs:
                text = d.get_text(strip=True)
                if text:
                    results_here.append(text)
        filtered = [txt for i, txt in enumerate(results_here) if i % 2 == 1]
        if is_win:
            wins_raw.extend(filtered)
        else:
            losses_raw.extend(filtered)

    return merge_consecutive(wins_raw), merge_consecutive(losses_raw)


# -------------------------------------------------------
# DEFENSE EXTRACTION
# battles-defense: texts[0] = player's defensive squad
# position = order attacked within the match (0 = first)
# -------------------------------------------------------
def extract_defense_placements(html):
    """
    Extracts the squads the player placed ON defense from battles-defense.
    Uses the explicit CSS class gac-counters-battle-summary__side--defense
    to get only the defender side, ignoring the attacker side entirely.
    position = order the battle appeared on the page (0 = first attacked)
    """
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

        # Use the explicit defender side class — this is the squad the player placed on defense
        defender_side = wrapper.select_one(
            ".gac-counters-battle-summary__side--defense"
        )
        if not defender_side:
            continue

        # The squad name is in a no-class div inside the defender side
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
#
# 1. Scrape all available matches (up to MAX_MATCHES)
# 2. Track position order per squad across matches
# 3. Separate fleets from squads
# 4. Infer division from total unique squads seen
# 5. Apply division limits:
#    - Fleets always go to back line, capped at max_back_fleets
#    - Remaining squads split by avg_position (lower half = front)
#    - Front capped at max_front_squads
#    - Back squads capped at max_back_squads
#    - No squad appears in both front and back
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
        squad_recency   = defaultdict(float)  # weighted score, recent matches count more

        total_matches = len(endings)

        for match_index, ending in enumerate(endings):
            html = await fetch_match_html(player_id, ending)
            placements = extract_defense_placements(html)
            total_in_match = len(placements)

            # Recency weight: match 0 (most recent) = 1.0, each older match decays by 0.25
            # e.g. match 0 = 1.0, match 1 = 0.75, match 2 = 0.50, match 3 = 0.25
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

        # Build full squad list with stats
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

        # Sort by recency score first (squads in recent matches rank higher),
        # then total appearances as tiebreaker
        all_squads.sort(key=lambda x: (x["recency_score"], x["total"]), reverse=True)

        # Get division from profile page (falls back to inference if not found)
        division = await get_player_division(player_id)
        if not division:
            division = infer_division(len(all_squads))
        limits = DIVISION_LIMITS[division]

        # Separate fleets and squads
        fleets  = [s for s in all_squads if s["is_fleet"]]
        squads  = [s for s in all_squads if not s["is_fleet"]]

        # Fleets always go to back line — take top N by consistency
        back_fleets = fleets[:limits["back_fleets"]]
        back_fleet_names = {s["name"] for s in back_fleets}

        # Sort remaining squads by avg_position to split front/back
        squads_sorted_by_pos = sorted(squads, key=lambda x: x["avg_position"])

        # Front = lowest avg_position squads, capped at front limit
        front_squads = squads_sorted_by_pos[:limits["front_squads"]]
        front_names  = {s["name"] for s in front_squads}

        # Back squads = next N after front, not already in front
        remaining_squads = [s for s in squads_sorted_by_pos if s["name"] not in front_names]
        back_squads = remaining_squads[:limits["back_squads"]]

        # Tag each squad with its final zone
        for s in front_squads:
            s["zone"] = "frontline"
            s["zone_label"] = "Front Line"
        for s in back_squads:
            s["zone"] = "backline"
            s["zone_label"] = "Back Line"
        for s in back_fleets:
            s["zone"] = "backline"
            s["zone_label"] = "Back Line (Fleet)"

        predictions = {
            "division":    division,
            "limits":      limits,
            "frontline":   front_squads,
            "back_squads": back_squads,
            "back_fleets": back_fleets,
        }

        return predictions

    try:
        result = asyncio.run(run())
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# -------------------------------------------------------
# AI SUMMARY (offense tab)
# -------------------------------------------------------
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


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
