#!/usr/bin/env python3
"""Build a low-frequency public LeagueMaster feed for Cardiff SRC A-H.

Uses only public LeagueMaster pages. It does not log in, bypass access controls,
rotate proxies, or retry around HTTP 403/429. If LeagueMaster blocks the request,
the run stops and the previous good JSON feed is preserved by the workflow.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup, Tag

ORIGIN = "https://walessquash.leaguemaster.co.uk"
BASE = f"{ORIGIN}/cgi-county/icounty.exe"
CLUB_ID = "5"
TEAM_RE = re.compile(r"^Cardiff [A-H]$", re.I)
DATE_PATTERNS = (
    "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y", "%d.%m.%Y", "%d.%m.%y",
    "%d %b %Y", "%d %B %Y",
)

KNOWN_COMPETITIONS = [
    {"id": "550", "name": "Premier Winter 2026", "phase": "Winter 2026"},
    {"id": "551", "name": "South East Winter 2026", "phase": "Winter 2026"},
]
WANTED_SPRING = ("Premier Spring 2027", "South East Spring 2027")
COLLECTOR_VERSION = 3
# Stable daily runs reuse unchanged completed-match player rows from the prior feed.


class FeedError(RuntimeError):
    pass


@dataclass
class Team:
    name: str
    division: str
    team_id: str
    division_id: str
    href: str
    competition_id: str
    competition_name: str

    @property
    def url(self) -> str:
        return urljoin(ORIGIN, self.href)


class LeagueMaster:
    def __init__(self, delay_seconds: float = 0.50, timeout_seconds: int = 30):
        self.delay = delay_seconds
        self.timeout = timeout_seconds
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "CSRC-LeagueDashboard/1.0 (+https://github.com/jj-call/csrc-leaguemaster-feed)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.8",
        })
        self.request_count = 0

    def get(self, url: str) -> str:
        if self.request_count:
            time.sleep(self.delay)
        response = self.session.get(url, timeout=self.timeout, allow_redirects=True)
        self.request_count += 1
        if response.status_code in (403, 429):
            raise FeedError(
                f"LeagueMaster returned HTTP {response.status_code} for {url}. "
                "Stopping rather than bypassing the site's access controls."
            )
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            raise FeedError(f"LeagueMaster returned HTTP {response.status_code} for {url}") from exc
        if re.search(r"COOKIES APPEAR NOT TO BE ALLOWED", response.text, re.I):
            raise FeedError("LeagueMaster did not accept the session cookie.")
        return response.text

    def switch_competition(self, comp_id: str) -> None:
        self.get(f"{BASE}/changecompetition?compid={comp_id}")


def cell_text(cell: Tag | None) -> str:
    return " ".join(cell.stripped_strings) if cell else ""


def query_param(href: str, key: str) -> str:
    values = parse_qs(urlparse(href).query).get(key, [])
    return values[0] if values else ""


def normalise_team(value: str) -> str:
    value = re.sub(r"\s+", " ", value or "").strip()
    if TEAM_RE.fullmatch(value):
        return "Cardiff " + value.split()[-1].upper()
    return value

def is_cardiff(value: str) -> bool:
    return bool(TEAM_RE.fullmatch(normalise_team(value)))


def clean_score(value: str) -> str:
    m = re.search(r"(-?\d+)\s*[-–:]\s*(-?\d+)", value or "")
    return f"{m.group(1)}-{m.group(2)}" if m else ""


def parse_date(value: str) -> str:
    candidate = re.sub(r"\s+", " ", value or "").strip()
    variants = [candidate, re.sub(r"\s+\d{1,2}:\d{2}.*$", "", candidate).strip()]
    for pattern in DATE_PATTERNS:
        for item in variants:
            try:
                return datetime.strptime(item, pattern).date().isoformat()
            except ValueError:
                pass
    matches = [
        re.search(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", candidate),
        re.search(r"\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}\b", candidate, re.I),
    ]
    for m in matches:
        if m:
            return parse_date(m.group(0))
    return ""


def discover_competitions(lm: LeagueMaster) -> list[dict[str, str]]:
    competitions = list(KNOWN_COMPETITIONS)
    try:
        html = lm.get(f"{BASE}/showsuperteamlist")
    except FeedError as exc:
        print(f"Competition discovery unavailable: {exc}; using known Winter 2026 IDs.", file=sys.stderr)
        return competitions

    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        if "changecompetition" not in href:
            continue
        label = cell_text(a)
        cid = query_param(href, "compid")
        if label and cid:
            found[label.lower()] = cid

    for label in WANTED_SPRING:
        cid = found.get(label.lower())
        if cid and not any(c["id"] == cid for c in competitions):
            competitions.append({"id": cid, "name": label, "phase": "Spring 2027"})
    return competitions


def parse_teams(html: str, comp_id: str, comp_name: str) -> list[Team]:
    """Pair each Cardiff team with its exact fixture link.

    LeagueMaster's table markup can be malformed enough that a parser sees much
    of the page as one row. The reliable public-page sequence is:
    Team Name link -> Division link -> View Fixtures/Results link.
    """
    soup = BeautifulSoup(html, "html.parser")
    teams: list[Team] = []
    seen: set[tuple[str, str]] = set()

    for fixture_link in soup.find_all("a", href=re.compile(r"showteamfixtures\?", re.I)):
        href = fixture_link.get("href", "")
        division_link = fixture_link.find_previous("a", href=True)
        if division_link is None:
            continue
        team_link = division_link.find_previous("a", href=True)
        if team_link is None:
            continue

        raw_name = re.sub(r"\s+", " ", cell_text(team_link)).strip()
        if not TEAM_RE.fullmatch(raw_name):
            continue
        name = normalise_team(raw_name)

        division = cell_text(division_link).strip()
        key = (name, href)
        if key in seen:
            continue
        seen.add(key)

        teams.append(Team(
            name=name,
            division=division,
            team_id=query_param(href, "teamid"),
            division_id=query_param(href, "divisionid"),
            href=href,
            competition_id=comp_id,
            competition_name=comp_name,
        ))

    return teams

def parse_fixtures(html: str, team: Team) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    fixtures: list[dict[str, Any]] = []

    for tr in soup.find_all("tr"):
        a = tr.find("a", href=re.compile(r"fixtureid=\d+", re.I))
        if not a:
            continue

        fixture_id = query_param(a.get("href", ""), "fixtureid")
        if not fixture_id:
            m = re.search(r"fixtureid=(\d+)", str(tr), re.I)
            fixture_id = m.group(1) if m else ""

        cells = tr.find_all(["td", "th"])
        values = [cell_text(c) for c in cells]
        date_idx = next((i for i, v in enumerate(values) if parse_date(v)), -1)
        if date_idx < 0 or date_idx + 2 >= len(values):
            continue

        date_iso = parse_date(values[date_idx])
        home = normalise_team(values[date_idx + 1])
        away = normalise_team(values[date_idx + 2])
        if not home or not away or not (is_cardiff(home) or is_cardiff(away)):
            continue

        score_cells = [clean_score(v) for v in values[date_idx + 3:]]
        score_cells = [s for s in score_cells if s]
        result = score_cells[0] if score_cells else ""
        games = score_cells[1] if len(score_cells) > 1 else ""

        fixtures.append({
            "fixture_id": fixture_id,
            "date": date_iso,
            "date_text": values[date_idx],
            "division": team.division,
            "division_id": team.division_id,
            "home_team": home,
            "away_team": away,
            "result": result,
            "games": games,
            "competition_id": team.competition_id,
            "competition_name": team.competition_name,
            "match_url": f"{BASE}/showmatch?divid={team.division_id}&fixtureid={fixture_id}",
        })

    return fixtures


def parse_nominations(html: str, competition: dict[str, str], teams: list[Team], nom_period: int) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    team_info = {t.name: t for t in teams}
    current_team = ""
    out: list[dict[str, Any]] = []

    for tr in soup.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if not cells:
            continue

        for c in cells:
            candidate = normalise_team(cell_text(c))
            if is_cardiff(candidate):
                current_team = candidate
                break

        if not current_team:
            continue

        player_cell: Tag | None = None
        player_link: Tag | None = None
        player_idx = -1

        for i, c in enumerate(cells):
            link = c.find("a", href=re.compile(r"showplayer\?", re.I))
            if link:
                player_cell, player_link, player_idx = c, link, i
                break

        if player_cell is None or player_link is None:
            continue

        player = cell_text(player_cell)
        if not player:
            continue

        seed = ""
        for c in reversed(cells[:player_idx]):
            v = cell_text(c).strip()
            if re.fullmatch(r"\d+", v):
                seed = v
                break
        if not seed:
            continue

        player_id = query_param(player_link.get("href", ""), "playerid")
        info = team_info.get(current_team)

        out.append({
            "player_id": player_id,
            "player": player,
            "team": current_team,
            "seed": int(seed),
            "nomination_period": nom_period,
            "division": info.division if info else "",
            "competition_id": competition["id"],
            "competition_name": competition["name"],
            "league_master_url": f"{BASE}/showplayer?compid={competition['id']}&playerid={player_id}" if player_id else "",
        })

    return out


def game_points(score_text: str) -> tuple[int, int]:
    home = away = 0
    for a, b in re.findall(r"(\d+)\s*/\s*(\d+)", score_text or ""):
        home += int(a)
        away += int(b)
    return home, away


def reverse_scores(score_text: str) -> str:
    return re.sub(r"(\d+)\s*/\s*(\d+)", lambda m: f"{m.group(2)}/{m.group(1)}", score_text or "")


def parse_player_matches(html: str, fixture: dict[str, Any]) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict[str, Any]] = []

    for tr in soup.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if len(cells) < 6:
            continue

        values = [cell_text(c).strip() for c in cells]
        nom_indexes = [i for i, v in enumerate(values) if re.fullmatch(r"\d+-\d+", v)]
        if len(nom_indexes) < 2:
            continue

        home_nom_i, away_nom_i = nom_indexes[0], nom_indexes[1]
        home_player_i, away_player_i = home_nom_i + 1, away_nom_i + 1
        if away_player_i >= len(cells):
            continue

        home_player, away_player = values[home_player_i], values[away_player_i]
        if not home_player or not away_player:
            continue

        after = values[away_player_i + 1:]
        integer_indexes = [i for i, v in enumerate(after) if re.fullmatch(r"\d+", v)]
        if len(integer_indexes) < 2:
            continue

        hg, ag = int(after[integer_indexes[0]]), int(after[integer_indexes[1]])
        score_start = integer_indexes[1] + 1
        score_text = " ".join(after[score_start:]).strip()
        hp, ap = game_points(score_text)

        home_link = cells[home_player_i].find("a", href=True)
        away_link = cells[away_player_i].find("a", href=True)
        home_id = query_param(home_link.get("href", ""), "playerid") if home_link else ""
        away_id = query_param(away_link.get("href", ""), "playerid") if away_link else ""

        def record(team_name: str, opponent_team: str, home_away: str, player_id: str, player: str,
                   nom_code: str, opponent: str, won_games: int, lost_games: int,
                   points_for: int, points_against: int, scores: str) -> dict[str, Any]:
            seed_match = re.search(r"-(\d+)$", nom_code)
            return {
                "competition_id": fixture["competition_id"],
                "competition_name": fixture["competition_name"],
                "fixture_id": fixture["fixture_id"],
                "date": fixture["date"],
                "division": fixture["division"],
                "team": team_name,
                "opponent_team": opponent_team,
                "home_away": home_away,
                "player_id": player_id,
                "player": player,
                "nomination_code": nom_code,
                "nomination_seed": int(seed_match.group(1)) if seed_match else None,
                "opponent_player": opponent,
                "result": "Won" if won_games > lost_games else "Lost" if won_games < lost_games else "Draw",
                "games_won": won_games,
                "games_lost": lost_games,
                "points_for": points_for,
                "points_against": points_against,
                "game_scores": scores,
                "team_result": fixture["result"],
                "match_url": fixture["match_url"],
            }

        if is_cardiff(fixture["home_team"]):
            out.append(record(
                fixture["home_team"], fixture["away_team"], "Home", home_id,
                home_player, values[home_nom_i], away_player, hg, ag, hp, ap, score_text
            ))

        if is_cardiff(fixture["away_team"]):
            out.append(record(
                fixture["away_team"], fixture["home_team"], "Away", away_id,
                away_player, values[away_nom_i], home_player, ag, hg, ap, hp, reverse_scores(score_text)
            ))

    # LeagueMaster can repeat the same rubber in malformed/duplicated table markup.
    # Keep one appearance per Cardiff team/player/nomination code for this fixture.
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in out:
        player_key = str(row.get("player_id") or row.get("player") or "").strip().lower()
        key = (str(row.get("team", "")), player_key, str(row.get("nomination_code", "")))
        if key not in unique:
            unique[key] = row
    return list(unique.values())


def merge_current_nominations(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    p2_teams = {(r["competition_id"], r["team"]) for r in rows if r["nomination_period"] == 2}
    filtered = [
        r for r in rows
        if r["nomination_period"] == 2 or (r["competition_id"], r["team"]) not in p2_teams
    ]

    def rank(name: str) -> int:
        if "Spring 2027" in name:
            return 2
        if "Winter 2026" in name:
            return 1
        return 0

    max_rank: dict[str, int] = {}
    for r in filtered:
        max_rank[r["team"]] = max(max_rank.get(r["team"], 0), rank(r["competition_name"]))

    current = [
        r for r in filtered
        if rank(r["competition_name"]) == max_rank.get(r["team"], 0)
    ]
    return sorted(current, key=lambda r: (r["team"], r["seed"], r["player"]))


def build_feed(previous: dict[str, Any] | None = None) -> dict[str, Any]:
    lm = LeagueMaster()
    competitions = discover_competitions(lm)

    previous = previous or {}
    cache_enabled = previous.get("collector_version") == COLLECTOR_VERSION
    previous_results: dict[tuple[str, str], str] = {}
    previous_player_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}

    if cache_enabled:
        for f in previous.get("fixtures", []):
            previous_results[(str(f.get("competition_id", "")), str(f.get("fixture_id", "")))] = str(f.get("result", ""))
        for row in previous.get("player_matches", []):
            key = (str(row.get("competition_id", "")), str(row.get("fixture_id", "")))
            previous_player_rows.setdefault(key, []).append(row)

    all_teams: list[Team] = []
    fixtures_by_key: dict[str, dict[str, Any]] = {}
    nomination_rows: list[dict[str, Any]] = []

    for comp in competitions:
        lm.switch_competition(comp["id"])
        team_html = lm.get(f"{BASE}/showteamlist")
        teams = [t for t in parse_teams(team_html, comp["id"], comp["name"]) if is_cardiff(t.name)]
        all_teams.extend(teams)

        for nom_period in (1, 2):
            url = f"{BASE}/showteamnominations?clubid={CLUB_ID}&compid={comp['id']}&nomperiod={nom_period}"
            try:
                nomination_rows.extend(parse_nominations(lm.get(url), comp, teams, nom_period))
            except FeedError:
                raise
            except Exception as exc:
                print(f"Warning: nominations {comp['name']} period {nom_period}: {exc}", file=sys.stderr)

        for team in teams:
            rows = parse_fixtures(lm.get(team.url), team)
            print(f"{team.name}: {len(rows)} fixture rows ({comp['name']})")
            for fixture in rows:
                fixtures_by_key[f"{fixture['competition_name']}|{fixture['fixture_id']}"] = fixture

    fixtures = sorted(
        fixtures_by_key.values(),
        key=lambda f: (f["date"] or "9999-12-31", f["fixture_id"])
    )

    if not all_teams:
        raise FeedError("No Cardiff A-H teams were found; refusing to publish an empty feed.")
    if not fixtures:
        raise FeedError("No Cardiff fixtures were found; refusing to publish an empty feed.")

    player_matches: list[dict[str, Any]] = []
    selected_comp = ""

    for fixture in fixtures:
        if not fixture["result"]:
            continue

        cache_key = (str(fixture["competition_id"]), str(fixture["fixture_id"]))
        cached_rows = previous_player_rows.get(cache_key, [])
        if cached_rows and previous_results.get(cache_key) == str(fixture["result"]):
            player_matches.extend(cached_rows)
            print(f"Fixture {fixture['fixture_id']}: reused {len(cached_rows)} cached Cardiff player appearances")
            continue

        if fixture["competition_id"] != selected_comp:
            lm.switch_competition(fixture["competition_id"])
            selected_comp = fixture["competition_id"]

        parsed = parse_player_matches(lm.get(fixture["match_url"]), fixture)
        print(f"Fixture {fixture['fixture_id']}: {len(parsed)} Cardiff player appearances")
        player_matches.extend(parsed)

    def phase_rank(name: str) -> int:
        if "Spring 2027" in name:
            return 2
        if "Winter 2026" in name:
            return 1
        return 0

    team_map: dict[str, Team] = {}
    for t in all_teams:
        existing = team_map.get(t.name)
        if existing is None or phase_rank(t.competition_name) > phase_rank(existing.competition_name):
            team_map[t.name] = t

    team_json = [
        {
            "team": t.name,
            "division": t.division,
            "team_id": t.team_id,
            "division_id": t.division_id,
            "competition_id": t.competition_id,
            "competition_name": t.competition_name,
            "url": t.url,
        }
        for t in sorted(team_map.values(), key=lambda t: t.name)
    ]

    completed = sum(1 for f in fixtures if f["result"])
    current_nominations = merge_current_nominations(nomination_rows)

    return {
        "schema_version": 1,
        "collector_version": COLLECTOR_VERSION,
        "source": "Squash Wales LeagueMaster public pages",
        "club": "Cardiff Squash & Racketball Club",
        "season": "2026/27",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "request_count": lm.request_count,
        "competitions": competitions,
        "summary": {
            "teams": len(team_json),
            "fixtures": len(fixtures),
            "completed_fixtures": completed,
            "upcoming_or_unscored": len(fixtures) - completed,
            "current_nominations": len(current_nominations),
            "player_appearances": len(player_matches),
        },
        "teams": team_json,
        "fixtures": fixtures,
        "current_nominations": current_nominations,
        "nomination_history_source": sorted(
            nomination_rows,
            key=lambda r: (r["competition_name"], r["nomination_period"], r["team"], r["seed"])
        ),
        "player_matches": sorted(
            player_matches,
            key=lambda r: (r["date"] or "", r["team"], r["player"])
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="data/cardiff-league.json")
    args = parser.parse_args()

    output = Path(args.output)
    previous: dict[str, Any] | None = None
    if output.exists():
        try:
            previous = json.loads(output.read_text(encoding="utf-8"))
        except Exception:
            previous = None

    try:
        feed = build_feed(previous)
    except FeedError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: unexpected scraper failure: {exc}", file=sys.stderr)
        return 3

    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(output.suffix + ".tmp")
    temp.write_text(json.dumps(feed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(output)

    print(json.dumps(feed["summary"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
