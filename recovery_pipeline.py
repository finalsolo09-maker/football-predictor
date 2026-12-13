"""EPL recovery candidate; never writes the operational database or P0."""
import argparse
import csv
import hashlib
import io
import json
import math
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

UTC = timezone.utc
UK = ZoneInfo("Europe/London")
SITE = "https://football-data.co.uk"
FIXTURES = f"{SITE}/fixtures.csv"
OUTPUT = Path("recovery_output")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fetch(url):
    for attempt in range(2):
        try:
            with urlopen(Request(url, headers={"User-Agent": "Football-Pipeline/1.0"}), timeout=25) as response:
                data = response.read(8_000_001)
                source = response.geturl()
            if not data or len(data) > 8_000_000:
                raise ValueError("invalid CSV size")
            return data, source
        except OSError:
            if attempt:
                raise


def csv_rows(data, required):
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        decoded = data.decode("cp1252")
    reader = csv.DictReader(io.StringIO(decoded, newline=""))
    if not required.issubset(reader.fieldnames or []):
        raise ValueError(f"CSV schema mismatch; expected {sorted(required)}")
    for row in reader:
        if any(str(row.get(field) or "").strip() for field in required):
            yield row


def uk_time(date, clock):
    date = date.strip()
    fmt = "%d/%m/%Y" if len(date.rsplit("/", 1)[-1]) == 4 else "%d/%m/%y"
    value = datetime.strptime(f"{date} {clock.strip()}", f"{fmt} %H:%M")
    if value.replace(tzinfo=UK, fold=0).utcoffset() != value.replace(tzinfo=UK, fold=1).utcoffset():
        raise ValueError(f"ambiguous/nonexistent UK kickoff: {value}")
    return value.replace(tzinfo=UK).astimezone(UTC)


def side(row, key):
    value = (row.get(key) or "").strip()
    if not value:
        raise ValueError(f"missing {key}")
    return value


def season_cutoff(as_of):
    local = as_of.astimezone(UK)
    start = local.year - (local.month < 7)
    return f"{start % 100:02d}{(start + 1) % 100:02d}", start


def parse_results(data, as_of, start):
    result = {}
    pair_seen = set()
    fields = {"Date", "Time", "Div", "HomeTeam", "AwayTeam", "FTHG", "FTAG"}
    for row in csv_rows(data, fields):
        if (row["Div"] or "").strip() != "E0":
            raise ValueError("non-EPL row in EPL results file")
        scores = [(row[key] or "").strip() for key in ("FTHG", "FTAG")]
        if not any(scores):
            continue
        if not all(re.fullmatch(r"[0-9]{1,2}", value) for value in scores):
            raise ValueError("invalid or incomplete FT90 score")
        kickoff = uk_time(side(row, "Date"), side(row, "Time"))
        # Impose a three-hour embargo after kickoff. No claim about historical
        # publication time: the live input hashes identify the observations without backdating them.
        if kickoff + timedelta(hours=3) > as_of:
            continue
        if not date_in_season(kickoff, start):
            raise ValueError("result outside configured season")
        home, away = side(row, "HomeTeam"), side(row, "AwayTeam")
        if home == away or (home, away) in pair_seen:
            raise ValueError("duplicate/invalid EPL result")
        pair_seen.add((home, away))
        result[(kickoff, home, away)] = tuple(map(int, scores))
    if not result:
        raise ValueError("no eligible EPL FT90 history")
    return result


def date_in_season(kickoff, start):
    year = kickoff.astimezone(UK).year
    month = kickoff.astimezone(UK).month
    return (year == start and month >= 7) or (year == start + 1 and month < 7)


def parse_fixtures(data, as_of, start, days, completed_pairs):
    fixtures = {}
    elapsed = set()
    epl_rows = 0
    fields = {"Div", "Date", "Time", "HomeTeam", "AwayTeam"}
    for row in csv_rows(data, fields):
        if (row["Div"] or "").strip() != "E0":
            continue
        epl_rows += 1
        if any((row.get(key) or "").strip() for key in ("FTHG", "FTAG", "FTR")):
            continue
        kickoff = uk_time(side(row, "Date"), side(row, "Time"))
        home, away = side(row, "HomeTeam"), side(row, "AwayTeam")
        if as_of - timedelta(days=10) <= kickoff <= as_of - timedelta(hours=3) and (home, away) not in completed_pairs:
            elapsed.add((kickoff, home, away))
        if not as_of < kickoff <= as_of + timedelta(days=days):
            continue
        if not date_in_season(kickoff, start):
            raise ValueError("fixture outside configured season")
        pair = (home, away)
        if home == away or pair in completed_pairs:
            raise ValueError("invalid fixture or fixture already in FT90 history")
        if pair in fixtures and fixtures[pair] != kickoff:
            raise ValueError("conflicting kickoff for one EPL fixture")
        fixtures[pair] = kickoff
    slate = sorted((kickoff, home, away) for (home, away), kickoff in fixtures.items())
    return slate, sorted(elapsed), epl_rows


def calculate_team_strengths(df):
    """팀별 평균 득점력과 실점력 계산"""
    if df.empty:
        return {}, {}, 1.2, 1.2
    
    home_attack = df.groupby('HomeTeam')['FTHG'].mean().to_dict()
    home_defense = df.groupby('HomeTeam')['FTAG'].mean().to_dict()
    away_attack = df.groupby('AwayTeam')['FTAG'].mean().to_dict()
    away_defense = df.groupby('AwayTeam')['FTHG'].mean().to_dict()
    
    league_avg_home = df['FTHG'].mean()
    league_avg_away = df['FTAG'].mean()
    
    return home_attack, home_defense, away_attack, away_defense, league_avg_home, league_avg_away

def run_simulation(lambda_home, lambda_away, n_sims=20000):
    np.random.seed(42)
    home_goals = np.random.poisson(max(lambda_home, 0.2), n_sims)
    away_goals = np.random.poisson(max(lambda_away, 0.2), n_sims)

    home_wins = np.sum(home_goals > away_goals)
    draws = np.sum(home_goals == away_goals)
    away_wins = np.sum(home_goals < away_goals)

    scores, counts = np.unique(list(zip(home_goals, away_goals)), axis=0, return_counts=True)
    top_idx = np.argsort(counts)[::-1][:3]
    top_scores = [f"{scores[i][0]}-{scores[i][1]} ({counts[i]/n_sims*100:.1f}%)" for i in top_idx]

    return {
        "home_win": round((home_wins / n_sims) * 100, 2),
        "draw": round((draws / n_sims) * 100, 2),
        "away_win": round((away_wins / n_sims) * 100, 2),
        "top_scores": ", ".join(top_scores)
    }



def publish(as_of, days, snapshot=None, require_fixtures=False):
    season, start = season_cutoff(as_of)
    results_url = f"{SITE}/mmz4281/{season}/E0.csv"
    if snapshot:
        # Replay inputs are passed explicitly and labelled, never accepted as P0.
        history_input, fixture_input = snapshot
        history_bytes, result_source = history_input.read_bytes(), str(history_input)
        fixture_bytes, fixture_source = fixture_input.read_bytes(), str(fixture_input)
    else:
        history_bytes, result_source = fetch(results_url)
        fixture_bytes, fixture_source = fetch(FIXTURES)
    matches = parse_results(history_bytes, as_of, start)
    fixtures, elapsed, feed_rows = parse_fixtures(fixture_bytes, as_of, start, days, {(h, a) for _, h, a in matches})
    known = {team for _, h, a in matches for team in (h, a)}
    if any(h not in known or a not in known for _, h, a in fixtures):
        raise ValueError("fixture contains an unmapped team; no silent team fallback")
    if require_fixtures and not fixtures:
        raise ValueError("no upcoming EPL fixtures in selected window")
    frame = pd.DataFrame([(h, a, x, y) for (_, h, a), (x, y) in sorted(matches.items())],
                         columns=["HomeTeam", "AwayTeam", "FTHG", "FTAG"])
    h_att, h_def, a_att, a_def, avg_h, avg_a = calculate_team_strengths(frame)
    output_mode = "REPLAY_NOT_P0" if snapshot else "LIVE_CANDIDATE_NOT_P0"
    rows = []
    for kickoff, home, away in fixtures:
        expected_home = (h_att.get(home, avg_h) + a_def.get(away, avg_h)) / 2
        expected_away = (a_att.get(away, avg_a) + h_def.get(home, avg_a)) / 2
        probabilities = run_simulation(expected_home, expected_away)
        values = [probabilities[key] for key in ("home_win", "draw", "away_win")]
        if not all(math.isfinite(x) and 0 <= x <= 100 for x in values) or abs(sum(values) - 100) > 0.02:
            raise ValueError("invalid model probabilities")
        rows.append((season, "E0", kickoff.isoformat(), home, away, as_of.isoformat(),
                     output_mode, round(expected_home, 2), round(expected_away, 2),
                     *values, probabilities["top_scores"]))
    OUTPUT.mkdir(exist_ok=False)
    db = OUTPUT / "predictions.sqlite"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""CREATE TABLE candidate_predictions (
            season TEXT NOT NULL, competition TEXT NOT NULL, kickoff_utc TEXT NOT NULL,
            home_team TEXT NOT NULL, away_team TEXT NOT NULL, as_of_utc TEXT NOT NULL,
            mode TEXT NOT NULL, expected_home REAL NOT NULL, expected_away REAL NOT NULL,
            home_win_pct REAL NOT NULL, draw_pct REAL NOT NULL, away_win_pct REAL NOT NULL,
            top_scores TEXT NOT NULL, PRIMARY KEY(season, competition, home_team, away_team),
            CHECK(kickoff_utc > as_of_utc), CHECK(home_team <> away_team))""")
        conn.executemany("INSERT INTO candidate_predictions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro",
                                 uri=True)) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        row_count = conn.execute("SELECT count(*) FROM candidate_predictions").fetchone()[0]
    if integrity != [("ok",)] or row_count != len(fixtures):
        raise RuntimeError("SQLite reread failed")
    audit = dict(mode=output_mode, status=("PASS_WITH_MISSING_HISTORY" if elapsed else "PASS") if row_count else "NO_FIXTURES_IN_WINDOW",
                 as_of_utc=as_of.isoformat(), season=season, history_rows=len(matches),
                 newest_eligible_history_kickoff=max(key[0] for key in matches).isoformat(),
                 fixture_rows=len(fixtures), sqlite_rows=row_count, sqlite_integrity="ok",
                 fixture_feed_epl_rows=feed_rows,
                 elapsed_fixtures_missing_from_results=[dict(kickoff_utc=k.isoformat(), home=h, away=a) for k,h,a in elapsed],
                 sqlite_sha256=digest(db.read_bytes()), results_source=result_source, fixture_source=fixture_source,
                 results_input_sha256=digest(history_bytes), fixtures_input_sha256=digest(fixture_bytes),
                 fixtures=[dict(kickoff_utc=k.isoformat(), home=h, away=a) for k,h,a in fixtures])
    (OUTPUT / "audit.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, indent=2))
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, nargs=2, metavar=("RESULTS_CSV", "FIXTURES_CSV"))
    parser.add_argument("--as-of", help="explicit UTC ISO timestamp; replay only")
    parser.add_argument("--days", type=int, default=3)
    parser.add_argument("--require-fixtures", action="store_true")
    args = parser.parse_args()
    if bool(args.replay) != bool(args.as_of):
        parser.error("--replay and --as-of must be supplied together")
    if not 1 <= args.days <= 14:
        parser.error("--days must be between 1 and 14")
    try:
        as_of = datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(UTC)
        if as_of.utcoffset() != timedelta(0):
            raise ValueError("--as-of must carry a UTC offset")
        publish(as_of, args.days, args.replay, args.require_fixtures)
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
        print(f"Recovery pipeline failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
