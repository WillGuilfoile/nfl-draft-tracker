#!/usr/bin/env python3
"""
NFL Draft Tracker – local proxy server.
Fetches ESPN's modern core API server-side (no CORS), assembles it into the
shape the frontend expects, and caches it for 2 minutes.

Run: python3 server.py
Then open: http://localhost:8080
"""
import http.server
import urllib.request
import urllib.parse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

PORT = 8080

CORE = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl"
ATH_URL = "https://site.web.api.espn.com/apis/common/v3/sports/football/nfl/athletes"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    "Accept": "application/json",
}

# In-memory cache: { year: (timestamp, data) }
_cache: dict = {}
CACHE_TTL = 120  # seconds


def fetch(url: str) -> dict:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.load(r)


def id_from_ref(ref: str) -> str:
    """Extract the numeric ID from a $ref URL (last path segment before '?')."""
    return ref.rstrip("/").split("?")[0].rsplit("/", 1)[-1]


def build_draft(year: int) -> dict:
    # 1 ── Fetch all rounds (includes picks with $ref for athlete + team)
    rounds_data = fetch(f"{CORE}/seasons/{year}/draft/rounds?limit=10")
    rounds_raw = rounds_data.get("items", [])

    # 2 ── Collect unique draft-athlete IDs and team IDs
    draft_athlete_ids = {}   # draft_athlete_id → (round, overall)
    team_ids = set()
    pick_meta = {}           # (round, overall) → {draft_athlete_id, team_id}

    for rnd in rounds_raw:
        rnum = rnd["number"]
        for p in rnd.get("picks", []):
            overall = p["overall"]
            tid = id_from_ref(p["team"]["$ref"])
            team_ids.add(tid)
            # Unselected picks in live drafts omit the "athlete" field entirely
            if "athlete" in p:
                did = id_from_ref(p["athlete"]["$ref"])
                draft_athlete_ids[did] = (rnum, overall)
            else:
                did = None
            pick_meta[(rnum, overall)] = {
                "draft_athlete_id": did,
                "team_id": tid,
                "status": p.get("status", {}).get("name", ""),
                "traded": p.get("traded", False),
                "tradeNote": p.get("tradeNote", ""),
            }

    # 3 ── Fetch all draft-athlete details concurrently
    def fetch_draft_athlete(did):
        return did, fetch(f"{CORE}/seasons/{year}/draft/athletes/{did}")

    # 4 ── Fetch all team details concurrently
    def fetch_team(tid):
        return tid, fetch(f"{CORE}/seasons/{year}/teams/{tid}")

    athletes_by_did = {}
    teams_by_tid = {}

    with ThreadPoolExecutor(max_workers=40) as ex:
        da_futures = {ex.submit(fetch_draft_athlete, did): did for did in draft_athlete_ids}
        tm_futures = {ex.submit(fetch_team, tid): tid for tid in team_ids}

        for f in as_completed(da_futures):
            try:
                did, data = f.result()
                athletes_by_did[did] = data
            except Exception:
                pass

        for f in as_completed(tm_futures):
            try:
                tid, data = f.result()
                teams_by_tid[tid] = data
            except Exception:
                pass

    # 5 ── Fetch college names for unique colleges concurrently
    college_ids = set()
    for a in athletes_by_did.values():
        cref = a.get("college", {}).get("$ref", "")
        if cref:
            college_ids.add(id_from_ref(cref))

    def fetch_college(cid):
        return cid, fetch(f"https://sports.core.api.espn.com/v2/colleges/{cid}")

    college_names = {}
    with ThreadPoolExecutor(max_workers=20) as ex:
        futures = {ex.submit(fetch_college, cid): cid for cid in college_ids}
        for f in as_completed(futures):
            try:
                cid, data = f.result()
                college_names[cid] = data.get("name", "")
            except Exception:
                pass

    # 6 ── Assemble into the shape the frontend expects
    out_rounds = []
    otc = None

    for rnd in rounds_raw:
        rnum = rnd["number"]
        out_picks = []

        for p in rnd.get("picks", []):
            overall = p["overall"]
            meta = pick_meta.get((rnum, overall), {})
            did = meta.get("draft_athlete_id")
            tid = meta.get("team_id")

            da = athletes_by_did.get(did, {}) if did else {}
            tm = teams_by_tid.get(tid, {})

            # Extract the NFL player ID from the college-football athlete $ref
            aref = da.get("athlete", {}).get("$ref", "")
            nfl_id = id_from_ref(aref) if aref else None

            # College name
            cref = da.get("college", {}).get("$ref", "")
            cid = id_from_ref(cref) if cref else ""
            college_name = college_names.get(cid, "")

            # Scouting analysis texts
            analysis = da.get("analysis", [])
            predraft = next((x["text"] for x in analysis if x.get("type") == "predraft"), None)
            postdraft = next((x["text"] for x in analysis if x.get("type") == "postdraft"), None)

            # Picks with no athlete field haven't been made yet
            pending = did is None
            pick_obj = {
                "id": f"pick_{overall}",
                "number": overall,
                "round": rnum,
                "pending": pending,
                "athlete": {
                    "id": nfl_id,
                    "displayName": da.get("displayName", "On the clock" if pending else "—"),
                    "position": {"abbreviation": da.get("position", {}).get("abbreviation", "—")},
                    "college": {"name": college_name, "id": cid},
                    "height": da.get("height"),
                    "weight": int(da.get("weight", 0)) if da.get("weight") else None,
                    "age": None,
                    "notes": (
                        [{"type": "predraft", "text": predraft}] if predraft else []
                    ) + (
                        [{"type": "postdraft", "text": postdraft}] if postdraft else []
                    ),
                    "biography": {"overview": predraft},
                },
                "team": {
                    "abbreviation": tm.get("abbreviation", ""),
                    "displayName": tm.get("displayName", ""),
                    "name": tm.get("name", ""),
                    "color": tm.get("color", ""),
                },
            }
            out_picks.append(pick_obj)

            # Detect on-the-clock pick: either ESPN marked it explicitly or athlete is missing
            if otc is None and (pending or meta.get("status") not in ("SELECTION_MADE", "")):
                otc = {
                    "team": pick_obj["team"],
                    "pick": {"number": overall},
                    "round": {"number": rnum},
                }

        out_rounds.append({"number": rnum, "picks": out_picks})

    return {"rounds": out_rounds, "onTheClock": otc}


def get_draft(year: int) -> bytes:
    now = time.time()
    if year in _cache:
        ts, data = _cache[year]
        if now - ts < CACHE_TTL:
            return data
    data = json.dumps(build_draft(year)).encode()
    _cache[year] = (now, data)
    return data


class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/api/draft":
            year = params.get("year", [""])[0]
            if not year.isdigit():
                self.send_error(400, "Missing or invalid year parameter")
                return
            try:
                body = get_draft(int(year))
                self._json(body)
            except Exception as e:
                self.send_error(502, f"Upstream error: {e}")

        elif parsed.path == "/api/athlete":
            aid = params.get("id", [""])[0]
            if not aid.isdigit():
                self.send_error(400, "Missing or invalid id parameter")
                return
            try:
                body = json.dumps(fetch(f"{ATH_URL}/{aid}")).encode()
                self._json(body)
            except Exception as e:
                self.send_error(502, f"Upstream error: {e}")

        else:
            super().do_GET()

    def _json(self, body: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print(f"  {self.address_string()} – {fmt % args}")


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    with http.server.HTTPServer(("", PORT), Handler) as srv:
        print(f"NFL Draft Tracker → http://localhost:{PORT}")
        print("Press Ctrl+C to stop.\n")
        srv.serve_forever()
