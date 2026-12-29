import argparse
import io
import logging
import os
import sys
import yaml

from config.settings import CBS_COOKIE, DRY_RUN
from config.season import baseball_in_season, periods_warning, OFFSEASON_NOTE
from cbs.auth import CBSAuth, CBSAuthError, CBSCookieExpiredError
from cbs.roster import get_roster
from cbs.waivers import get_available_players
from cbs.lineup import get_current_lineup
from mlb.stats import enrich_roster, enrich_players
from agent.decisions import run_decisions
from agent.football_decisions import run_football_decisions
from agent.summary import format_tldr
from agent.history import load_history, save_history, update_and_annotate, prune_history
from data.models import Team
from sports.baseball.lineup_optimizer import classify_sp_advice

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

OUTPUT_PATH = "logs/latest_output.md"
HISTORY_PATH = "logs/history.json"

class _Tee:
    def __init__(self, a, b):
        self.a, self.b = a, b
    def write(self, s):
        self.a.write(s)
        self.b.write(s)
    def flush(self):
        self.a.flush()
        self.b.flush()

# Sports with a real decision pipeline implemented (run_decisions() for
# baseball, run_football_decisions() for football -- see the sport dispatch
# in run_league() below). football's pipeline is intentionally limited
# (roster legality + open-slot waiver targets only, no performance-based
# scoring yet -- see agent/football_decisions.py's docstring) but it is
# real, CBS-data-grounded logic, not a stub, so it's safe to enable here.
# mcp_server.py's own _SUPPORTED_SPORTS stays baseball-only until each
# individual MCP tool (daily_decisions, waiver_recommendations, etc.) is
# updated to dispatch by sport the same way this loop now does.
_SUPPORTED_SPORTS = {"baseball", "football"}

def load_leagues(path=None):
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "config", "leagues.yaml")
    with open(path) as f:
        return yaml.safe_load(f) or {}

def run_league(auth, league, sport, run_type, dry_run, history=None):
    lid = league["cbs_league_id"]
    tid = str(league["cbs_team_id"])
    name = league.get("name", lid)
    print(f"\n=== {name} ({sport}) ===")

    if lid == "FILL_IN" or tid == "FILL_IN":
        print(" League/team ID not configured -- skipping.")
        return None

    roster = get_roster(auth, lid, tid, sport)
    print(f"  Roster: {len(roster)} players")
    for rs in roster[:5]:
        print(f"  {rs.slot:>4} {rs.player.name} ({rs.player.team})")
    if len(roster) > 5:
        print(f"  ... and {len(roster) - 5} more")

    # mlb.stats enrichment (enrich_roster/enrich_players) matches players
    # against MLB stat feeds by name/team -- meaningless (and a wasted API
    # call, or worse a false-positive name match) for NFL players, so it's
    # baseball-only.
    if sport == "baseball":
        try:
            enrich_roster(roster)
            enriched = sum(1 for rs in roster if rs.player.stats)
            print(f"  Stats enriched: {enriched}/{len(roster)} roster players")
        except Exception as e:
            print(f"  Stats enrichment: unavailable ({e})")

    lineup = get_current_lineup(auth, lid, tid, sport)
    starting = sum(1 for s in lineup if s["is_starting"])
    print(f"  Lineup: {starting}/{len(lineup)} starting")

    if run_type in ("daily", "waivers"):
        try:
            available = get_available_players(auth, lid, sport)
            print(f"  Free agents visible: {len(available)}")
            if sport == "baseball":
                try:
                    enrich_players(available)
                except Exception:
                    pass
        except Exception as e:
            print(f"  Free agents: unavailable ({e})")

    print()
    if run_type in ("daily", "weekly", "waivers"):
        try:
            team = Team(id=tid, name=name, roster=roster)
            if sport == "football":
                result = run_football_decisions(auth, lid, league, team, sport)
            else:
                result = run_decisions(auth, lid, league, team, sport)
            if history is not None:
                update_and_annotate(result, history, lid)
            _print_decisions(result, dry_run)
            return result
        except Exception as e:
            print(f"  Decisions unavailable: {e}")
            logger.exception("run_decisions failed for %s", lid)
            return None

_CHURN_THRESHOLD = 4  # total adds+drops above this triggers the guardrail
_PRIORITY_CAP = 3     # show at most this many items per section when capped

def _move_volume(actions: list) -> int:
    """Count total recommended moves (adds + cuts) across all action types."""
    total = 0
    for action in actions:
        if action.get("type") == "waiver_adds":
            total += len(action.get("recommendations", []))
        elif action.get("type") == "drop_candidates":
            for severity in ("cut", "monitor"):
                total += sum(
                    1 for d in action.get("drops", [])
                    if d.get("severity") == severity
                )
    return total

def _print_decisions(result, dry_run):
    fmt = result.get("format", "")
    print(f"  Format: {fmt}")

    actions = result.get("actions", [])
    total_moves = _move_volume(actions)
    capped = total_moves >= _CHURN_THRESHOLD
    if capped:
        print(f"\n  ⚠ CHURN GUARD: {total_moves} moves recommended -- "
              f"showing top {_PRIORITY_CAP} per section. "
              f"Prioritize ruthlessly; avoid making all moves at once.")

    for action in actions:
        atype = action.get("type", "")

        if atype == "matchup_summary":
            print(f"  Matchup: {action.get('summary', '')}")
            # ENH 6: print every scored category (not just the losing ones)
            # so output never obscures what the league actually scores.
            standings = action.get("category_standings", [])
            if standings:
                parts = []
                for c in standings:
                    mark = "T" if c.get("tied") else ("W" if c.get("winning") else "L")
                    parts.append(f"{c['category']} {mark} ({c['my_value']}-{c['opp_value']})")
                print(f"  All categories ({len(standings)}): {' | '.join(parts)}")
            pri = action.get("priority_cats", [])
            if pri:
                print(f"  Priority categories (losing, easiest first): {', '.join(pri)}")

        elif atype == "roto_summary":
            print(f"  Standings: {action.get('summary', '')}")
            # ENH 6: print every scored category with its roto rank.
            standings = action.get("category_standings", [])
            if standings:
                parts = [f"{c['category']} rank={c['rank']}" for c in standings]
                print(f"  All categories ({len(standings)}): {' | '.join(parts)}")
            weak = action.get("weak_cats", [])
            if weak:
                print(f"  Weakest categories: {', '.join(weak)}")

        elif atype == "nl_eligibility_warnings":
            for w in action.get("warnings", []):
                print(f"  !! {w['warning']}")

        elif atype == "roster_legality":
            # Football only (agent/football_decisions.py) -- mirrors the
            # exact phrasing CBS itself uses in its "ROSTER WARNINGS" UI
            # (see sports/football/roster_rules.py's module docstring).
            req = action.get("starters_required", 0)
            present = action.get("starters_present", 0)
            if action.get("legal"):
                print(f"  Roster: legal ({present}/{req} starters filled)")
            else:
                print(f"  Roster: ILLEGAL ({present}/{req} starters filled)")
                for issue in action.get("issues", []):
                    print(f"    !! {issue}")

        elif atype == "waiver_targets":
            # Football only. For hard_chargers/east_coast (both PPR),
            # ranked by FantasyPros' points_ppr projection when available
            # (ranking_source == "fantasypros_projected_ppr"); for f_league,
            # ranked by an estimate of its own tiered scoring formula
            # (ranking_source == "fantasypros_estimated_sfflf_points"); any
            # league with no projections data falls back to ownership_pct
            # ascending -- see sports/football/waivers.py.
            by_slot = action.get("by_slot", {})
            if by_slot:
                ranking_source = action.get("ranking_source", "ownership_pct")
                print(f"\n  --- Waiver Targets (ranked by {ranking_source}) ---")
                if action.get("fa_source") == "fantasypros_fallback":
                    print("  ⚠️  CBS's live free-agent connector was down -- this pool is "
                         "FantasyPros-derived (no real ownership% available).")
                for slot, players in by_slot.items():
                    print(f"  {slot}:")
                    for p in players:
                        pos = "/".join(p.get("positions", []))
                        proj = p.get("projected_points")
                        proj_str = f", proj {proj:.1f} pts" if proj is not None else ""
                        upgrade = p.get("upgrade_over")
                        fit_str = (f"upgrade over {upgrade[0]} (+{upgrade[1]:.1f} pts)"
                                  if upgrade else "open slot")
                        print(f"    + {p['player']} ({p.get('team','?')}) [{pos}] "
                              f"-- {fit_str}, owned {p.get('ownership_pct', 0):.1f}%{proj_str}")

        elif atype == "waiver_targets_unavailable":
            print(f"\n  --- Waiver Targets ---")
            print(f"  ⚠️  {action.get('reason', 'Free agents unavailable.')}")

        elif atype == "keeper_guidance":
            # Football only (agent/football_decisions.py / sports/football/keepers.py).
            print(f"\n  --- Keepers ---")
            if not action.get("is_keeper_league"):
                print(f"  {action.get('note', 'Not a keeper league.')}")
            else:
                cap = action.get("max_keepers")
                cap_str = str(cap) if cap is not None else "unknown"
                print(f"  Keeper league -- max {cap_str}, "
                      f"selected by: {action.get('decided_by') or '?'}, "
                      f"deadline: {action.get('selection_deadline') or '?'}")
                print(f"  {action.get('note', '')}")
                keeps = action.get("recommended_keeps", [])
                if keeps:
                    src = action.get("ranking_source") or "?"
                    print(f"  Recommended keeps (via {src}): {', '.join(keeps)}")
                other = action.get("other_eligible", [])
                if other:
                    label = "Other eligible" if keeps else "Keeper-eligible roster"
                    print(f"  {label}: {', '.join(other)}")
                expired = action.get("contract_expired", [])
                if expired:
                    print(f"  Contract expired (not keeper-eligible, to draft "
                          f"pool): {', '.join(expired)}")

        elif atype in ("streaming_sp", "streaming_sp_next_week"):
            recs = action.get("recommendations", [])
            offset = action.get("week_offset", 0)
            if atype == "streaming_sp_next_week":
                label = f"  Week +{offset} 2-starters"
            else:
                label = "  Streaming SP"
            if recs:
                print(f"{label} ({action.get('note', '')}):")
                for r in recs:
                    # BUG 5 item 5: label the true start count (3+ in
                    # extended periods) instead of a hardcoded "2-START".
                    starts = r.get("starts", 1)
                    tag = f" [{starts}-START]" if starts >= 2 else ""
                    bb = " [BB-2START ⚡ elite hold]" if r.get("back_to_back") else ""
                    dtag = f" [{r['_days']}]" if "_days" in r else ""
                    print(f"   + {r['player']} ({r['team']}){tag}{bb}{dtag} "
                          f"score={r['score']} {r.get('reason', '')}")
            else:
                print(f"{label}: no candidates above threshold")

        elif atype == "waiver_adds":
            recs = action.get("recommendations", [])
            if recs:
                shown = recs[:_PRIORITY_CAP] if capped else recs
                extra = len(recs) - len(shown)
                note = f" (top {len(shown)} shown -- {extra} more suppressed)" if extra else ""
                print(f"  Waiver adds ({len(recs)} suggestions){note}:")
                for r in shown:
                    cats = r.get("helps_cats") or []
                    pos = "/".join(r.get("positions", []))
                    dtag = f" [{r['_days']}]" if "_days" in r else ""
                    stats = r.get("_stats") or {}

                    # Closer Monkey tag for SV picks
                    cm_tag = ""
                    if r.get("cm_role"):
                        role_map = {
                            "closer": "CLOSER",
                            "first_in_line": "1st-in-line",
                            "second_in_line": "2nd-in-line",
                        }
                        lbl = role_map.get(r["cm_role"], r["cm_role"])
                        comm = " [committee]" if r.get("cm_committee") else ""
                        cm_tag = f" [CM: {lbl}{comm} | {r.get('cm_tendency','')}]"

                    # Savant snippet
                    sav_parts = []
                    if stats.get("sv_barrel_pct") is not None:
                        sav_parts.append(f"Brl%={stats['sv_barrel_pct']:.1f}")
                    if stats.get("sv_xwoba") is not None:
                        sav_parts.append(f"xwOBA={stats['sv_xwoba']:.3f}")
                    if stats.get("sv_xera") is not None:
                        sav_parts.append(f"xERA={stats['sv_xera']:.2f}")
                    sav_tag = (" [" + " | ".join(sav_parts) + "]") if sav_parts else ""

                    print(f"   + {r['player']} ({r.get('team','?')}) "
                          f"[{pos}]{dtag} helps: {', '.join(cats)}{cm_tag}{sav_tag}")

        elif atype == "drop_candidates":
            drops = action.get("drops", [])
            cut = [d for d in drops if d["severity"] == "cut"]
            monitor = [d for d in drops if d["severity"] == "monitor"]
            if drops:
                print(f"\n  --- Drop Candidates ---")
                if cut:
                    shown_cut = cut[:_PRIORITY_CAP] if capped else cut
                    extra_cut = len(cut) - len(shown_cut)
                    note_cut = f" (top {len(shown_cut)} -- {extra_cut} more)" if extra_cut else ""
                    print(f"  CUT ({len(cut)}) -- below replacement level{note_cut}:")
                    for d in shown_cut:
                        pos = "/".join(d.get("positions", []))
                        rep = d.get("replace_with")
                        dtag = f" [{d['_days']}]" if "_days" in d else ""
                        mark = "active" if d.get("is_starting") else "bench"
                        rstr = f" => add {rep}" if rep else ""
                        print(f"   DROP {d['player']} ({d['team']}) [{pos}] [{mark}]{dtag}")
                        print(f"        {d['reason']}{rstr}")
                if monitor:
                    print(f"  MONITOR ({len(monitor)}) -- borderline:")
                    for d in monitor:
                        pos = "/".join(d.get("positions", []))
                        rep = d.get("replace_with")
                        dtag = f" [{d['_days']}]" if "_days" in d else ""
                        rstr = f" => consider {rep}" if rep else ""
                        print(f"   WATCH {d['player']} ({d['team']}) [{pos}]{dtag}")
                        print(f"         {d['reason']}{rstr}")

        elif atype == "trade_urgency":
            days_left = action.get("days_left")
            deadline  = action.get("deadline", "")
            if days_left is not None and days_left <= 0:
                print(f"\n  ⏰ Trade deadline is TODAY ({deadline}).")
            else:
                plural = "" if days_left == 1 else "s"
                print(f"\n  ⏰ Trade deadline in {days_left} day{plural} ({deadline}).")

        elif atype == "trade_window_closed":
            deadline = action.get("deadline", "")
            print(f"\n  Trade deadline ({deadline}) has passed for this league -- "
                  f"trade signals and trade board are suppressed for the rest of the season.")

        elif atype == "trade_signals":
            signals = action.get("signals", [])
            if signals:
                sells = [s for s in signals if s["signal"] == "sell_high"]
                buys  = [s for s in signals if s["signal"] == "buy_low"]
                print(f"\n  --- Trade Value Signals ---")
                if sells:
                    print(f"  SELL HIGH ({len(sells)}) -- outpacing projections:")
                    for s in sells[:4]:
                        pos  = "/".join(s.get("positions", []))
                        conf = s.get("confidence", "")
                        print(f"   ~ {s['name']} ({s['team']}) [{pos}] [{conf}]")
                        print(f"      {s['reason']}")
                if buys:
                    print(f"  BUY LOW ({len(buys)}) -- underperforming on other teams:")
                    for s in buys[:4]:
                        pos       = "/".join(s.get("positions", []))
                        conf      = s.get("confidence", "")
                        owner     = s.get("_owner", "")
                        owner_str = f" owned by: {owner}" if owner else ""
                        print(f"   ~ {s['name']} ({s['team']}) [{pos}] [{conf}]{owner_str}")
                        print(f"      {s['reason']}")

        elif atype == "trade_leads":
            profile = action.get("profile", {})
            leads = action.get("leads", [])
            n_teams = action.get("n_teams", 0)
            if profile or leads:
                print(f"\n  --- Trade Board ({n_teams} teams scanned) ---")
                if profile:
                    surplus = ", ".join(profile.get("surplus", [])) or "none"
                    deficit = ", ".join(profile.get("deficit", [])) or "none"
                    print(f"  My surplus (can sell): {surplus}")
                    print(f"  My deficit (need buy): {deficit}")
                if leads:
                    print(f"  Top trade targets:")
                    for lead in leads:
                        i_want    = ", ".join(lead.get("i_want", [])) or "\u2014"
                        they_want = ", ".join(lead.get("they_want", [])) or "\u2014"
                        align = lead.get("alignment", 0)
                        print(f"   >> {lead['team_name']} [alignment={align}]")
                        print(f"      They have: {i_want}")
                        print(f"      They need: {they_want}")

        elif atype == "closer_news":
            posts = action.get("posts", [])
            if posts:
                print(f"\n  --- Closer Monkey News ---")
                for p in posts:
                    label = "RAPID REACTION" if "rapid" in p["title"].lower() else "LEDGER"
                    print(f"  [{label}] {p['title']}")
                    if p.get("summary"):
                        for line in p["summary"].split("\n")[:3]:
                            line = line.strip()
                            if line:
                                print(f"    {line}")
                    if p.get("link"):
                        print(f"    {p['link']}")

        elif atype == "daily_lineup":
            today_str = action.get("today", "")
            advice = action.get("advice", [])
            teams_ct = len(action.get("teams_playing", []))
            no_bench = action.get("no_bench", False)
            swaps = action.get("swaps", [])

            print(f"\n  --- Daily Lineup ({today_str}, {teams_ct} MLB teams playing) ---")

            # BUG 5 fix: players on the MLB injured list are cross-checked
            # (mlb.injuries.fetch_active_il() via agent/decisions.py) BEFORE
            # any other advice logic runs, so a probable-starter feed lag can
            # never surface as a "move to active" recommendation. Filter them
            # out of every other bucket and show them in their own section --
            # previously this renderer had no "on_il" case at all, so an IL
            # player either fell through silently or (if still tagged
            # start/ok upstream) could still show up as "move to active!".
            on_il = [a for a in advice if a["advice"] == "on_il"]

            if no_bench:
                # Bug fix (2026-08-15, P0): use is_probable_starter (via
                # classify_sp_advice), not advice in ("start","ok") -- see
                # that helper's docstring for the live incident this caused.
                _sp = classify_sp_advice(advice)
                sp_on      = _sp["confirmed"]
                sp_pending = _sp["pending"]
                sp_off     = _sp["benched"]
                bat_off = [a for a in advice if "SP" not in a["positions"]
                            and "RP" not in a["positions"] and a["advice"] == "bench"]
                bat_on  = [a for a in advice if "SP" not in a["positions"]
                            and "RP" not in a["positions"] and a["advice"] in ("start", "ok")]

                if sp_on:
                    print(f"  SPs pitching today ({len(sp_on)}):")
                    for a in sp_on:
                        print(f"    {a['player']} ({a['team']})")
                else:
                    print("  SPs pitching today: none confirmed yet")
                if sp_pending:
                    print(f"  SPs on a team playing today, NOT yet confirmed starting ({len(sp_pending)}):")
                    for a in sp_pending:
                        print(f"    {a['player']} ({a['team']}) {a['reason']}")
                if sp_off:
                    print(f"  SPs NOT pitching today ({len(sp_off)}) [no bench -- FYI only]:")
                    for a in sp_off:
                        print(f"    {a['player']} ({a['team']}) {a['reason']}")
                if bat_off:
                    print(f"  Batters with no game today ({len(bat_off)}) [no bench -- FYI only]:")
                    for a in bat_off:
                        pos = "/".join(a["positions"])
                        print(f"    {a['player']} ({a['team']}) [{pos}] -- 0 stats today")
                # ENH 4/7: batters confirmed OUT of the official posted lineup
                # (CBS still shows them active) -- more authoritative than a
                # generic off-day guess.
                not_in_lineup = [a for a in advice if a.get("advice") == "out_of_lineup"]
                if not_in_lineup:
                    print(f"  NOT in today's posted lineup ({len(not_in_lineup)}) [no bench -- FYI only]:")
                    for a in not_in_lineup:
                        print(f"    {a['player']} ({a['team']}) {a['reason']}")
                if on_il:
                    print(f"  On injured list - do not activate ({len(on_il)}):")
                    for a in on_il:
                        print(f"    🚑 {a['player']} ({a['team']}) {a['reason']}")
                confirmed_ct = sum(1 for a in bat_on if a.get("lineup_label") == "confirmed")
                print(f"  Batters with games today: {len(bat_on)} ({confirmed_ct} confirmed in posted lineup)")

            else:
                # Bug fix (2026-08-15, P0): use is_probable_starter (via
                # classify_sp_advice), not advice in ("start","ok") -- see
                # that helper's docstring for the live incident this caused.
                _sp = classify_sp_advice(advice)
                sp_on      = _sp["confirmed"]
                sp_pending = _sp["pending"]
                sp_off     = _sp["benched"]
                bat_off = [a for a in advice if "SP" not in a["positions"]
                            and "RP" not in a["positions"] and a["advice"] == "bench"]
                bat_on  = [a for a in advice if "SP" not in a["positions"]
                            and "RP" not in a["positions"] and a["advice"] in ("start", "ok")]

                if sp_on:
                    print(f"  SPs starting today ({len(sp_on)}):")
                    for a in sp_on:
                        mark = "active" if a["is_starting"] else "BENCH - move to active!"
                        print(f"    [{mark:>24}] {a['player']} ({a['team']})")
                else:
                    print("  SPs starting today: none confirmed yet")
                if sp_pending:
                    print(f"  SPs on a team playing today, NOT yet confirmed starting ({len(sp_pending)}):")
                    for a in sp_pending:
                        print(f"    {a['player']} ({a['team']}) {a['reason']}")
                if sp_off:
                    print(f"  SPs NOT starting today ({len(sp_off)}):")
                    for a in sp_off:
                        mark = "ACTIVE - bench!" if a["is_starting"] else "already benched"
                        print(f"    [{mark:>20}] {a['player']} ({a['team']}) {a['reason']}")
                if bat_off:
                    print(f"  Batters with off days - bench these ({len(bat_off)}):")
                    for a in bat_off:
                        mark = "ACTIVE - bench!" if a["is_starting"] else "already benched"
                        pos = "/".join(a["positions"])
                        print(f"    [{mark:>20}] {a['player']} ({a['team']}) [{pos}]")
                # ENH 4/7: batters confirmed OUT of the official posted
                # lineup (CBS still shows them active) -- distinct from a
                # generic "off day" guess, and NOT overridden by the
                # must-start floor (see sports/baseball/lineup_optimizer.py).
                not_in_lineup = [a for a in advice if a.get("advice") == "out_of_lineup"]
                if not_in_lineup:
                    print(f"  NOT in today's posted lineup ({len(not_in_lineup)}):")
                    for a in not_in_lineup:
                        mark = "ACTIVE - bench!" if a["is_starting"] else "already benched"
                        print(f"    [{mark:>20}] {a['player']} ({a['team']}) {a['reason']}")
                if on_il:
                    print(f"  On injured list - do not activate ({len(on_il)}):")
                    for a in on_il:
                        print(f"    🚑 {a['player']} ({a['team']}) {a['reason']}")
                confirmed_ct = sum(1 for a in bat_on if a.get("lineup_label") == "confirmed")
                expected_ct  = sum(1 for a in bat_on if a.get("lineup_label") == "expected")
                print(f"  Batters with games today: {len(bat_on)} "
                      f"({confirmed_ct} confirmed in posted lineup, {expected_ct} expected -- lineup not posted yet)")

        if atype == "daily_lineup" and swaps:
            print(f"\n  --- Legal Lineup Swaps ({len(swaps)}) [ENH 2: every eligible slot considered] ---")
            for s in swaps:
                in_pos = "/".join(s.get("in_positions", []))
                print(f"    SWAP IN {s['in']} [{in_pos}] -> {s['out_slot']} "
                      f"(bench {s['out']})")
                print(f"      {s['reason']}")

        elif atype == "injury_report":
            txns = action.get("transactions", [])
            roster_hits = action.get("roster_hits", [])
            roster_norms = action.get("roster_norms", set())

            print(f"\n  --- Injury Report (last 7 days) ---")

            if roster_hits:
                print(f"  \u2605 YOUR ROSTER PLAYERS:")
                for t in roster_hits:
                    icon = "\U0001f691" if t["type"] == "placed" else ("\u2705" if t["type"] == "activated" else "\U0001f504")
                    date_str = t.get("date", "")
                    try:
                        from datetime import datetime
                        _dt = datetime.strptime(date_str[:10], "%Y-%m-%d")
                        date_str = f"{_dt.month}/{_dt.day}"
                    except Exception:
                        pass
                    print(f"    {icon} {t['player']} ({t['team']}) \u2014 {t['type_desc']} [{date_str}]")

            other_txns = [t for t in txns if t["norm"] not in roster_norms]
            if other_txns:
                placed    = [t for t in other_txns if t["type"] == "placed"]
                activated = [t for t in other_txns if t["type"] == "activated"]
                if placed:
                    print(f"  \U0001f691 Placed ({len(placed)}):", ", ".join(
                        f"{t['player']} ({t['team']})" for t in placed[:8]))
                if activated:
                    print(f"  \u2705 Activated ({len(activated)}):", ", ".join(
                        f"{t['player']} ({t['team']})" for t in activated[:8]))

            if not txns:
                print("  No IL moves in the last 7 days.")

    if dry_run:
        print(f"\n  DRY_RUN=True -- no submissions made.")

def _write_output(header, body):
    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        f.write(header)
        f.write(body)

def main():
    parser = argparse.ArgumentParser(description="CBS Fantasy Agent")
    parser.add_argument("--run", choices=["daily", "weekly", "waivers", "lineup"],
                        default="daily")
    parser.add_argument("--league", default="all")
    parser.add_argument("--sport", default="all")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    dry = args.dry_run or DRY_RUN
    header_line = (f"CBS Fantasy Agent -- run={args.run}, league={args.league}, "
                   f"sport={args.sport}, dry_run={dry}")
    print(header_line)

    try:
        auth = CBSAuth(CBS_COOKIE)
        auth.get_session()
    except CBSAuthError as e:
        print(f"\nAuth setup failed:\n{e}")
        return 1

    history = load_history(HISTORY_PATH)
    prune_history(history)

    config = load_leagues()
    results = []
    ran = 0

    body_buf = io.StringIO()
    original_stdout = sys.stdout
    sys.stdout = _Tee(original_stdout, body_buf)

    try:
        print(header_line)

        for sport, leagues in config.items():
            # config/leagues.yaml now also carries top-level `season_start`/
            # `periods` keys (BUG 5 fix, see config/periods.py) that aren't
            # sport -> [league, ...] entries -- skip anything that isn't a
            # list of league dicts.
            if not isinstance(leagues, list):
                continue
            # Any sport listed here but not yet in _SUPPORTED_SPORTS has
            # config (league IDs/scoring rules) but no decision pipeline
            # wired up -- skip it rather than risk running the wrong
            # sport's logic (run_league()'s sport dispatch below assumes
            # every sport it's handed is in _SUPPORTED_SPORTS).
            if sport not in _SUPPORTED_SPORTS:
                if args.sport in (sport,):
                    print(f"\n=== {sport} === (not yet supported by the agent "
                          f"pipeline -- config only; skipping)")
                continue
            if args.sport not in ("all", sport):
                continue
            if sport == "baseball" and not baseball_in_season(config):
                print(f"\n{OFFSEASON_NOTE}")
                continue
            if sport == "baseball" and periods_warning():
                print(f"\n{periods_warning()}")
            for league in leagues or []:
                # A real league entry always has cbs_league_id -- this also
                # filters out non-league list entries under a reserved key
                # (e.g. leagues.yaml's `periods:` table, which is itself a
                # list of {n,start,end} dicts, not league dicts).
                if not isinstance(league, dict) or "cbs_league_id" not in league:
                    continue
                if args.league not in ("all", league.get("id")):
                    continue
                try:
                    result = run_league(auth, league, sport, args.run, dry,
                                        history=history)
                    if result:
                        results.append(result)
                        ran += 1
                except CBSCookieExpiredError as e:
                    print(f"\nSession expired:\n{e}")
                    sys.stdout = original_stdout
                    return 1
                except Exception as e:
                    print(f"  ERROR in {league.get('name', '?')}: {e}")
                    logger.exception("run_league failed")

        if ran == 0:
            print("No leagues matched the --league/--sport filters.")
        print("\nDone.")

    finally:
        sys.stdout = original_stdout

    save_history(history, HISTORY_PATH)

    body = body_buf.getvalue()
    if results:
        tldr = format_tldr(results)
        _write_output(tldr + "\n", body)
        print(f"\n[Output written to {OUTPUT_PATH}]")
    else:
        _write_output("", body)

    return 0

if __name__ == "__main__":
    sys.exit(main())
