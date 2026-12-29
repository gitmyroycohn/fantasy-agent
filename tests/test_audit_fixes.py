"""Regression tests for the five fixes from the 2026-11-16 / 12-29 audits."""
from datetime import date

import agent.decisions as decisions
import mlb.schedule as schedule
from config.season import baseball_season, periods_warning
from data.models import Player, WaiverPlayer
from mlb.lineups import batting_order_for, lineup_status_for
from mlb.stats import _lookup
from mlb.teams import norm_name


def _wp(i, name, team="BOS", pos="CF"):
    return WaiverPlayer(player=Player(id=str(i), name=name, position=pos, team=team),
                        ownership_pct=0.0)


def test_suffixes_match_but_surnames_survive():
    assert norm_name("Bobby Witt Jr.") == norm_name("Bobby Witt")
    assert norm_name("Ken Griffey, Sr.") == norm_name("Ken Griffey")
    assert norm_name("Luis Garcia III") == "luisgarcia"
    assert norm_name("Jose Iglesias") == "joseiglesias"
    assert norm_name("Ji") == "ji"


def test_short_team_codes_match_long_ones():
    posted = {"players": {"bobbywitt": {"team": "KCR", "batting_order": 2}},
              "posted_teams": {"KCR"}}
    assert lineup_status_for("Bobby Witt", "KC", posted) == "confirmed"
    assert batting_order_for("Bobby Witt", "KC", posted) == 2
    assert lineup_status_for("Someone Else", "KC", posted) == "not_in_lineup"
    stats = {"HR": 30}
    assert _lookup(_wp(1, "Bobby Witt", "KC", "SS").player, {}, {"bobbywitt_kcr": stats}) == stats


def test_starter_hand_is_looked_up(monkeypatch):
    game = {"teams": {
        "home": {"team": {"abbreviation": "KC"}, "probablePitcher": {"id": 1, "fullName": "A B"}},
        "away": {"team": {"abbreviation": "TB"}, "probablePitcher": {"id": 2, "fullName": "C D"}}}}
    monkeypatch.setattr(schedule, "_fetch_today_games", lambda d: [game])
    monkeypatch.setattr(schedule, "_fetch_pitch_hands", lambda ids: {1: "L", 2: "R"})
    m = schedule.todays_matchups(date(2026, 7, 1))[0]
    assert (m["home_starter_hand"], m["away_starter_hand"]) == ("L", "R")


def test_roto_waiver_pool_is_not_cut_off(monkeypatch):
    pool = [_wp(i, f"{'A' if i < 500 else 'Z'}ed Player{i}") for i in range(1000)]
    seen = {}

    def fake_fetch(auth, league_id, sport, position="all", limit=0):
        return pool[:limit] if limit else pool

    class Stop(Exception):
        pass

    def fake_filter(waivers, label=""):
        seen["n"] = len(waivers)
        raise Stop

    monkeypatch.setattr(decisions, "fetch_waiver_wire", fake_fetch)
    monkeypatch.setattr(decisions, "_filter_active_roster", fake_filter)
    monkeypatch.setattr(decisions, "check_nl_eligibility", lambda players: [])

    class Team:
        def players(self):
            return []

    try:
        decisions._roto_decisions(None, "x", {}, Team(), "baseball")
    except Stop:
        pass
    assert seen["n"] == 1000


def test_season_year_and_stale_period_table():
    assert baseball_season(date(2026, 12, 29)) == 2026
    assert baseball_season(date(2027, 1, 15)) == 2026
    assert baseball_season(date(2027, 4, 1)) == 2027
    assert periods_warning(date(2026, 7, 1)) is None
    assert "does not cover 2027-04-10" in periods_warning(date(2027, 4, 10))


def test_hitting_matchups_runs_for_short_team_code(monkeypatch):
    """End to end through the MCP tool, with every network call stubbed."""
    import mcp_server as server
    import mlb.injuries
    import mlb.lineups
    import mlb.splits
    import mlb.stats
    import mlb.weather
    from data.models import RosterSlot

    game = {"home_team": "KCR", "away_team": "TBR", "home_starter_hand": "R",
            "away_starter_hand": "L", "home_starter_name": "H P",
            "away_starter_name": "A P", "park_factor": 100, "park_factor_hr": 100}
    roster = [RosterSlot(slot="SS", player=Player(id="1", name="Bobby Witt",
                                                  position="SS", team="KC"))]
    monkeypatch.setattr(schedule, "todays_matchups", lambda d=None: [game])
    monkeypatch.setattr(mlb.splits, "fetch_batter_splits", lambda *a: {})
    monkeypatch.setattr(mlb.splits, "fetch_recent_form", lambda *a: {})
    monkeypatch.setattr(mlb.injuries, "fetch_active_il", lambda: {})
    monkeypatch.setattr(mlb.stats, "enrich_roster", lambda r: None)
    monkeypatch.setattr(mlb.weather, "fetch_game_weather", lambda *a: {})
    monkeypatch.setattr(mlb.lineups, "fetch_posted_lineups", lambda *a: {"players": {}, "posted_teams": set()})
    monkeypatch.setattr(mlb.stats, "_fetch_stats", lambda *a: {})
    monkeypatch.setattr(server, "_get_auth", lambda: None)
    monkeypatch.setattr(server, "cbs_get_roster", lambda *a: roster)
    monkeypatch.setattr(server, "_resolve_leagues",
                        lambda _: [({"cbs_league_id": "x", "cbs_team_id": 1, "name": "T"}, "baseball")])
    out = server.hitting_matchups("all", "2026-07-01")
    assert "Bobby Witt" in out and "KC" in out
    assert "error" not in out.lower() and "no game" not in out.lower()
