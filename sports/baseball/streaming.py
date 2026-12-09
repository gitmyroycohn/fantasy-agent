"""
Streaming SP logic for Pins & Pills (H2H categories).

Identifies the best available SPs to add before the weekly Monday lock,
targeting pitchers who contribute W, K, QS, and keep ERA/WHIP manageable.

2-start pitchers get a large scoring bonus — starting twice in a week is
the single biggest edge in H2H categories (double the IP, K, W opportunities).
"""
import re
import logging
from data.models import WaiverPlayer, Player  # noqa: F401 (Player used by type hints)
from config.settings import MIN_SP_OWNERSHIP_DROP, MAX_ERA_STREAMER, MIN_K9_STREAMER

logger = logging.getLogger(__name__)

TWO_START_BONUS = 8.0   # dominant factor — 2-starters float to the top


def rank_streaming_sps(
    waiver_players: list[WaiverPlayer],
    current_cat_standings: dict,
    two_starters: dict[str, int] = None,   # {norm_name: num_starts} from mlb.schedule
    start_dates: dict[str, tuple] = None,  # {norm_name: (iso_date, ...)} from mlb.schedule
    max_results: int = 5,
) -> list[dict]:
    """
    Score and rank available SPs for streaming.
    Returns a list of recommendation dicts, best first.

    two_starters: pass the result of mlb.schedule.two_start_pitchers() to
    give 2-start pitchers a large scoring bonus.

    start_dates: pass the result of mlb.schedule.two_start_pitcher_dates()
    (or the "start_dates" entry threaded through from mlb.schedule's window
    fetch) to attach each candidate's real probable-start date(s) to the
    output as "start_dates". Added 2026-08-15 so a "2-START" claim is
    directly verifiable against the actual calendar dates it's counting,
    instead of only a bare count -- see mlb.schedule.two_start_pitcher_dates()
    docstring for the investigation this closes out.
    """
    two_starters = two_starters or {}
    start_dates  = start_dates or {}

    sp_candidates = [
        wp for wp in waiver_players
        if "SP" in wp.player.positions
        and wp.ownership_pct < MIN_SP_OWNERSHIP_DROP
    ]

    scored = []
    for wp in sp_candidates:
        norm  = _norm(wp.player.name)
        starts = two_starters.get(norm, 1)   # default to 1 if not in schedule yet
        dates  = start_dates.get(norm, ())
        score = _score_sp(wp.player, current_cat_standings, starts)
        if score > 0:
            _stats = wp.player.stats or {}
            scored.append({
                "player":      wp.player.name,
                "team":        wp.player.team,
                "ownership":   wp.ownership_pct,
                "starts":      starts,
                "start_dates": list(dates),
                "score":       round(score, 2),
                "reason":      _reason(wp.player, current_cat_standings, starts),
                "era":         _stats.get("ERA", "?"),
                "k9":          _stats.get("K9",  "?"),
            })

    scored.sort(key=lambda x: x["score"], reverse=True)
    logger.info("Ranked %d SP streaming candidates (%d two-starters in pool)",
                len(scored), sum(1 for s in scored if s["starts"] >= 2))
    return scored[:max_results]


def _score_sp(player: Player, standings: dict, starts: int = 1) -> float:
    """
    Heuristic score based on:
    - Number of starts this week (2-starters get a large bonus)
    - ERA relative to threshold
    - K/9 contribution
    - Whether we're losing W, K, QS categories
    """
    stats = player.stats or {}
    era   = stats.get("ERA", 99.0)
    k9    = stats.get("K9", 0.0)
    whip  = stats.get("WHIP", 9.0)
    ip    = stats.get("IP", 0.0)

    # Require at least 10 IP to avoid fluky ERA 0.0 from tiny samples
    if ip < 10 or era > MAX_ERA_STREAMER or k9 < MIN_K9_STREAMER:
        # 2-starters with no stats yet still worth surfacing (just lower score)
        if starts >= 2 and ip == 0:
            return TWO_START_BONUS * 0.5   # half bonus — unverified arm
        return 0.0

    score = 0.0

    # Multi-start bonus — biggest single factor. Scales with actual start
    # count (BUG 5 item 5): in extended periods (e.g. the 14-day Period 16)
    # an SP can make 3-4 starts, and that's worth more than a plain 2-starter.
    if starts >= 2:
        score += TWO_START_BONUS + max(0, starts - 2) * (TWO_START_BONUS * 0.5)

    # Reward pitchers who help losing categories
    if standings.get("K", {}).get("winning") is False:
        score += k9 * 0.4
    if standings.get("W", {}).get("winning") is False:
        score += 2.0
    if standings.get("QS", {}).get("winning") is False:
        score += 1.5
    if standings.get("ERA", {}).get("winning") is False and era < 3.50:
        score += 1.0
    if standings.get("WHIP", {}).get("winning") is False and whip < 1.15:
        score += 1.0

    # Baseline quality floor
    score += max(0, (4.50 - era) * 0.3)
    score += max(0, (k9 - MIN_K9_STREAMER) * 0.2)

    return score


def _reason(player: Player, standings: dict, starts: int = 1) -> str:
    parts = []

    if starts >= 2:
        # BUG 5 item 5: report the true start count (3+ in extended periods
        # like the 14-day Period 16) instead of always saying "2-START".
        parts.append(f"*** {starts}-START PERIOD ***")

    stats = player.stats
    if stats:
        era  = stats.get("ERA", "?")
        k9   = stats.get("K9", "?")
        whip = stats.get("WHIP", "?")
        parts.append(f"ERA {era}, K/9 {k9}, WHIP {whip}")

    # BUG fix (2026-08-01): this module only ever recommends starting
    # pitchers ("SP" in wp.player.positions, see rank_streaming_sps). SPs
    # essentially never record saves or holds -- those are reliever stats.
    # The old set included "SV"/"S"/"HLD", so every streaming recommendation
    # made while saves was a losing category got a misleading "helps: S"
    # tag on a player who will not help that category. INNdGS added since
    # it's a category a streamed SP directly and reliably contributes to.
    _PITCHER_CATS = {"K", "W", "QS", "ERA", "WHIP", "K9", "INNdGS"}
    losing_pitcher = [cat for cat, s in standings.items()
                      if s.get("winning") is False and cat in _PITCHER_CATS]
    if losing_pitcher:
        parts.append(f"helps: {', '.join(losing_pitcher)}")

    return " | ".join(parts)


from mlb.teams import norm_name as _norm
