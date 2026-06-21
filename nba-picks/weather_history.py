"""
Historial de clima × resultados MLB.

Descarga partidos históricos (statsapi.mlb.com, gratis) y el clima
en cada estadio (Open-Meteo Archive, gratis, sin API key) para construir
una tabla de correlación: estadio × condición climática → carreras promedio.

Uso:
    python weather_history.py              # descarga 2 temporadas por defecto
    python weather_history.py --seasons 3  # backfill 3 temporadas
    python weather_history.py --query "Chicago Cubs"  # muestra stats del estadio
"""

import argparse
import math
import sqlite3
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import requests

try:
    from zoneinfo import ZoneInfo
    _HAS_ZONEINFO = True
except ImportError:
    _HAS_ZONEINFO = False

DB_PATH      = "picks_history.db"
MLB_API      = "https://statsapi.mlb.com/api/v1"
OPEN_METEO   = "https://archive-api.open-meteo.com/v1/archive"

# Coordenadas, orientación y timezones de los 30 estadios MLB
STADIUM_INFO: dict[str, dict] = {
    "Arizona Diamondbacks":  {"lat": 33.4453, "lon": -112.0667, "open_air": False, "cf_bearing": 350, "tz": "America/Phoenix"},
    "Atlanta Braves":        {"lat": 33.8907, "lon":  -84.4677, "open_air": True,  "cf_bearing":  10, "tz": "America/New_York"},
    "Baltimore Orioles":     {"lat": 39.2838, "lon":  -76.6215, "open_air": True,  "cf_bearing":  18, "tz": "America/New_York"},
    "Boston Red Sox":        {"lat": 42.3467, "lon":  -71.0972, "open_air": True,  "cf_bearing":  92, "tz": "America/New_York"},
    "Chicago Cubs":          {"lat": 41.9484, "lon":  -87.6553, "open_air": True,  "cf_bearing":  95, "tz": "America/Chicago"},
    "Chicago White Sox":     {"lat": 41.8299, "lon":  -87.6338, "open_air": True,  "cf_bearing": 355, "tz": "America/Chicago"},
    "Cincinnati Reds":       {"lat": 39.0979, "lon":  -84.5082, "open_air": True,  "cf_bearing":   5, "tz": "America/New_York"},
    "Cleveland Guardians":   {"lat": 41.4962, "lon":  -81.6852, "open_air": True,  "cf_bearing": 350, "tz": "America/New_York"},
    "Colorado Rockies":      {"lat": 39.7559, "lon": -104.9942, "open_air": True,  "cf_bearing":   5, "tz": "America/Denver"},
    "Detroit Tigers":        {"lat": 42.3390, "lon":  -83.0485, "open_air": True,  "cf_bearing": 350, "tz": "America/New_York"},
    "Houston Astros":        {"lat": 29.7573, "lon":  -95.3555, "open_air": False, "cf_bearing": 350, "tz": "America/Chicago"},
    "Kansas City Royals":    {"lat": 39.0517, "lon":  -94.4803, "open_air": True,  "cf_bearing":   5, "tz": "America/Chicago"},
    "Los Angeles Angels":    {"lat": 33.8003, "lon": -117.8827, "open_air": True,  "cf_bearing": 350, "tz": "America/Los_Angeles"},
    "Los Angeles Dodgers":   {"lat": 34.0739, "lon": -118.2400, "open_air": True,  "cf_bearing":  20, "tz": "America/Los_Angeles"},
    "Miami Marlins":         {"lat": 25.7781, "lon":  -80.2198, "open_air": False, "cf_bearing": 350, "tz": "America/New_York"},
    "Milwaukee Brewers":     {"lat": 43.0280, "lon":  -87.9712, "open_air": False, "cf_bearing": 350, "tz": "America/Chicago"},
    "Minnesota Twins":       {"lat": 44.9817, "lon":  -93.2776, "open_air": True,  "cf_bearing":  10, "tz": "America/Chicago"},
    "New York Mets":         {"lat": 40.7571, "lon":  -73.8458, "open_air": True,  "cf_bearing": 355, "tz": "America/New_York"},
    "New York Yankees":      {"lat": 40.8296, "lon":  -73.9262, "open_air": True,  "cf_bearing": 350, "tz": "America/New_York"},
    "Athletics":             {"lat": 38.5803, "lon": -121.4992, "open_air": True,  "cf_bearing":   5, "tz": "America/Los_Angeles"},
    "Philadelphia Phillies": {"lat": 39.9061, "lon":  -75.1665, "open_air": True,  "cf_bearing": 340, "tz": "America/New_York"},
    "Pittsburgh Pirates":    {"lat": 40.4469, "lon":  -80.0057, "open_air": True,  "cf_bearing": 350, "tz": "America/New_York"},
    "San Diego Padres":      {"lat": 32.7076, "lon": -117.1570, "open_air": True,  "cf_bearing":  10, "tz": "America/Los_Angeles"},
    "San Francisco Giants":  {"lat": 37.7786, "lon": -122.3893, "open_air": True,  "cf_bearing":  15, "tz": "America/Los_Angeles"},
    "Seattle Mariners":      {"lat": 47.5914, "lon": -122.3325, "open_air": False, "cf_bearing": 350, "tz": "America/Los_Angeles"},
    "St. Louis Cardinals":   {"lat": 38.6226, "lon":  -90.1928, "open_air": True,  "cf_bearing": 355, "tz": "America/Chicago"},
    "Tampa Bay Rays":        {"lat": 27.7682, "lon":  -82.6534, "open_air": False, "cf_bearing": 350, "tz": "America/New_York"},
    "Texas Rangers":         {"lat": 32.7473, "lon":  -97.0832, "open_air": False, "cf_bearing": 350, "tz": "America/Chicago"},
    "Toronto Blue Jays":     {"lat": 43.6414, "lon":  -79.3894, "open_air": False, "cf_bearing": 350, "tz": "America/New_York"},
    "Washington Nationals":  {"lat": 38.8730, "lon":  -77.0074, "open_air": True,  "cf_bearing": 350, "tz": "America/New_York"},
}

# Límites de los buckets de temperatura
_TEMP_COLD    =  50.0   # < 50°F → cold
_TEMP_COOL    =  65.0   # 50-65°F → cool
_TEMP_NEUTRAL =  80.0   # 65-80°F → neutral
                        # > 80°F → hot

# Límites de viento
_WIND_CALM    =  8.0    # < 8 mph → calm (sin efecto meaningful)
_WIND_COMP_TH =  0.35   # |cos(angle)| < 0.35 → crosswind


# ── Base de datos ─────────────────────────────────────────────────────────────

def setup_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS weather_game_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                game_date   TEXT NOT NULL,
                home_team   TEXT NOT NULL,
                away_team   TEXT NOT NULL,
                runs_home   INTEGER,
                runs_away   INTEGER,
                runs_total  INTEGER,
                temp_f      REAL,
                wind_mph    REAL,
                wind_deg    INTEGER,
                cf_bearing  INTEGER,
                wind_comp   REAL,
                temp_bucket TEXT,
                wind_bucket TEXT,
                season      INTEGER,
                is_dome     INTEGER DEFAULT 0,
                UNIQUE(game_date, home_team, away_team)
            )
        """)
        conn.commit()


def _store_game(game: dict, temp_f, wind_mph, wind_deg, wind_comp,
                cf_bearing: int, temp_bucket, wind_bucket,
                is_dome: bool, season: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT OR IGNORE INTO weather_game_history
                (game_date, home_team, away_team, runs_home, runs_away, runs_total,
                 temp_f, wind_mph, wind_deg, cf_bearing, wind_comp,
                 temp_bucket, wind_bucket, season, is_dome)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            game["game_date"],
            game["home_team"],
            game["away_team"],
            game["runs_home"],
            game["runs_away"],
            game["runs_total"],
            round(temp_f, 1) if temp_f is not None else None,
            round(wind_mph, 1) if wind_mph is not None else None,
            int(wind_deg) if wind_deg is not None else None,
            cf_bearing,
            round(wind_comp, 3) if wind_comp is not None else None,
            temp_bucket,
            wind_bucket,
            season,
            1 if is_dome else 0,
        ))
        conn.commit()


# ── Clasificación de condiciones ──────────────────────────────────────────────

def _calc_wind_comp(wind_deg: float | int, cf_bearing: int) -> float:
    """
    Componente del viento en la dirección home→CF.
    +1.0 = viento soplando hacia CF (ayuda a bateadores).
    -1.0 = viento soplando hacia home plate (ayuda a pitchers).
    """
    wind_toward = (wind_deg + 180) % 360
    angle_diff  = abs(wind_toward - cf_bearing)
    if angle_diff > 180:
        angle_diff = 360 - angle_diff
    return round(math.cos(math.radians(angle_diff)), 3)


def _classify_weather(temp_f: float, wind_mph: float,
                       wind_comp: float, is_dome: bool) -> tuple[str, str]:
    if is_dome:
        return "dome", "dome"

    # Temperatura
    if temp_f < _TEMP_COLD:
        temp_bucket = "cold"
    elif temp_f < _TEMP_COOL:
        temp_bucket = "cool"
    elif temp_f < _TEMP_NEUTRAL:
        temp_bucket = "neutral"
    else:
        temp_bucket = "hot"

    # Viento
    if wind_mph < _WIND_CALM:
        wind_bucket = "calm"
    elif abs(wind_comp) < _WIND_COMP_TH:
        wind_bucket = "cross"
    elif wind_comp >= _WIND_COMP_TH:
        wind_bucket = "out"     # viento hacia el outfield → más carreras
    else:
        wind_bucket = "in"      # viento hacia home plate → menos carreras

    return temp_bucket, wind_bucket


# ── Open-Meteo: clima histórico ───────────────────────────────────────────────

def fetch_stadium_weather(lat: float, lon: float, tz: str,
                           start_date: str, end_date: str) -> dict | None:
    """
    Descarga datos horarios de temperatura y viento para un estadio.
    Retorna el dict 'hourly' de Open-Meteo o None en caso de error.
    """
    try:
        r = requests.get(OPEN_METEO, params={
            "latitude":        lat,
            "longitude":       lon,
            "start_date":      start_date,
            "end_date":        end_date,
            "hourly":          "temperature_2m,windspeed_10m,winddirection_10m",
            "temperature_unit": "fahrenheit",
            "windspeed_unit":  "mph",
            "timezone":        tz,
        }, timeout=30)
        r.raise_for_status()
        return r.json().get("hourly")
    except Exception as e:
        print(f"    [WARN] Open-Meteo error ({lat},{lon}): {e}")
        return None


def _game_local_hour(game_dt_utc: str, tz: str) -> str | None:
    """
    Convierte la hora UTC del juego a la hora local (YYYY-MM-DDTHH:00).
    Retorna None si la conversión falla.
    """
    if not game_dt_utc:
        return None
    try:
        utc_dt = datetime.fromisoformat(game_dt_utc.replace("Z", "+00:00"))
        if _HAS_ZONEINFO:
            local_dt = utc_dt.astimezone(ZoneInfo(tz))
        else:
            # Fallback: EST offset (no daylight saving) — buena aproximación
            _OFFSETS = {
                "America/New_York":    -5, "America/Chicago":     -6,
                "America/Denver":      -7, "America/Phoenix":     -7,
                "America/Los_Angeles": -8,
            }
            offset = _OFFSETS.get(tz, -5)
            local_dt = utc_dt + timedelta(hours=offset)
        return local_dt.strftime("%Y-%m-%dT%H:00")
    except Exception:
        return None


def _lookup_weather_at(hourly: dict, target_hour_str: str) -> dict | None:
    """
    Busca el clima de la hora más cercana al juego en los datos horarios de Open-Meteo.
    """
    times = hourly.get("time", [])
    if not times:
        return None

    # Búsqueda directa
    if target_hour_str in times:
        idx = times.index(target_hour_str)
    else:
        # Buscar la hora más cercana (máx 3 horas de diferencia)
        try:
            target_dt = datetime.strptime(target_hour_str, "%Y-%m-%dT%H:%M")
        except ValueError:
            try:
                target_dt = datetime.strptime(target_hour_str, "%Y-%m-%dT%H:00")
            except ValueError:
                return None

        best_diff = float("inf")
        idx = -1
        for i, t in enumerate(times):
            try:
                dt = datetime.strptime(t, "%Y-%m-%dT%H:%M")
            except ValueError:
                try:
                    dt = datetime.strptime(t, "%Y-%m-%dT%H:00")
                except ValueError:
                    continue
            diff = abs((dt - target_dt).total_seconds())
            if diff < best_diff:
                best_diff = diff
                idx = i

        if idx < 0 or best_diff > 3 * 3600:
            return None

    temps = hourly.get("temperature_2m", [])
    winds = hourly.get("windspeed_10m", [])
    dirs  = hourly.get("winddirection_10m", [])

    if idx >= len(temps) or idx >= len(winds) or idx >= len(dirs):
        return None

    return {
        "temp_f":    float(temps[idx]),
        "wind_mph":  float(winds[idx]),
        "wind_deg":  float(dirs[idx]),
    }


# ── MLB Stats API: resultados históricos ──────────────────────────────────────

def fetch_historical_games(season: int) -> list[dict]:
    """
    Descarga todos los partidos de temporada regular completados para el año dado.
    """
    start = f"{season}-04-01"
    end   = f"{season}-10-31"

    all_games  = []
    chunk_size = 30  # días por request

    current = datetime.strptime(start, "%Y-%m-%d")
    end_dt  = datetime.strptime(end, "%Y-%m-%d")

    while current <= end_dt:
        chunk_end = min(current + timedelta(days=chunk_size - 1), end_dt)

        try:
            r = requests.get(f"{MLB_API}/schedule", params={
                "sportId":   1,
                "startDate": current.strftime("%Y-%m-%d"),
                "endDate":   chunk_end.strftime("%Y-%m-%d"),
                "gameType":  "R",
                "hydrate":   "linescore,team",
                "fields":    ("dates,date,games,gamePk,gameDate,status,"
                              "teams,home,away,team,name,score,abstractGameState"),
            }, timeout=30)
            r.raise_for_status()
        except Exception as e:
            print(f"    [WARN] MLB schedule fetch error ({current.date()}): {e}")
            current += timedelta(days=chunk_size)
            time.sleep(1)
            continue

        for date_entry in r.json().get("dates", []):
            for g in date_entry.get("games", []):
                state = g.get("status", {}).get("abstractGameState", "")
                if state != "Final":
                    continue

                home = g.get("teams", {}).get("home", {})
                away = g.get("teams", {}).get("away", {})

                runs_home = home.get("score")
                runs_away = away.get("score")

                if runs_home is None or runs_away is None:
                    continue

                try:
                    runs_home = int(runs_home)
                    runs_away = int(runs_away)
                except (ValueError, TypeError):
                    continue

                all_games.append({
                    "game_pk":    g.get("gamePk"),
                    "game_date":  date_entry.get("date", ""),
                    "game_dt_utc": g.get("gameDate", ""),
                    "home_team":  home.get("team", {}).get("name", ""),
                    "away_team":  away.get("team", {}).get("name", ""),
                    "runs_home":  runs_home,
                    "runs_away":  runs_away,
                    "runs_total": runs_home + runs_away,
                })

        current += timedelta(days=chunk_size)
        time.sleep(0.4)

    return all_games


# ── Proceso principal ─────────────────────────────────────────────────────────

def build_weather_history(seasons: int = 2):
    """
    Descarga y almacena historial de clima × resultados para N temporadas.
    """
    setup_db()

    current_year = date.today().year
    years = list(range(current_year - seasons, current_year))

    for year in years:
        print(f"\n=== Temporada {year} ===")

        games = fetch_historical_games(year)
        if not games:
            print("  Sin partidos encontrados.")
            continue
        print(f"  {len(games)} partidos completados")

        # Agrupar por equipo local (= estadio)
        games_by_team: dict[str, list] = defaultdict(list)
        for g in games:
            if g["home_team"]:
                games_by_team[g["home_team"]].append(g)

        for home_team, team_games in sorted(games_by_team.items()):
            info = STADIUM_INFO.get(home_team)
            if not info:
                continue

            is_dome    = not info.get("open_air", True)
            cf_bearing = info["cf_bearing"]

            if is_dome:
                for g in team_games:
                    _store_game(g, None, None, None, None,
                                cf_bearing=cf_bearing,
                                temp_bucket="dome", wind_bucket="dome",
                                is_dome=True, season=year)
                print(f"  {home_team:30s}: {len(team_games):3d} partidos (estadio cerrado)")
                continue

            # Fetch datos horarios de clima para la temporada completa
            tz         = info.get("tz", "America/New_York")
            season_end = f"{year}-10-31"
            # Para temporadas pasadas usa la fecha de fin de temporada
            actual_end = min(season_end, date.today().isoformat())
            hourly = fetch_stadium_weather(
                info["lat"], info["lon"], tz,
                f"{year}-04-01", actual_end,
            )

            stored = 0
            for g in team_games:
                target_hour = _game_local_hour(g["game_dt_utc"], tz)
                weather     = _lookup_weather_at(hourly, target_hour) if hourly and target_hour else None

                if weather:
                    temp_f    = weather["temp_f"]
                    wind_mph  = weather["wind_mph"]
                    wind_deg  = weather["wind_deg"]
                    wind_comp = _calc_wind_comp(wind_deg, cf_bearing)
                    t_bucket, w_bucket = _classify_weather(temp_f, wind_mph, wind_comp, False)
                else:
                    temp_f = wind_mph = wind_deg = wind_comp = None
                    t_bucket = w_bucket = None

                _store_game(g, temp_f, wind_mph, wind_deg, wind_comp,
                            cf_bearing=cf_bearing,
                            temp_bucket=t_bucket, wind_bucket=w_bucket,
                            is_dome=False, season=year)
                stored += 1

            print(f"  {home_team:30s}: {stored:3d} partidos guardados "
                  f"({'con' if hourly else 'sin'} datos de clima)")
            time.sleep(0.5)  # rate limit Open-Meteo

    print("\n  Historial completado.")
    _print_summary()


def _print_summary():
    """Imprime resumen de los datos almacenados."""
    with sqlite3.connect(DB_PATH) as conn:
        n = conn.execute("SELECT COUNT(*) FROM weather_game_history").fetchone()[0]
        seasons = conn.execute(
            "SELECT MIN(season), MAX(season) FROM weather_game_history"
        ).fetchone()
    print(f"\n  weather_game_history: {n} partidos, "
          f"temporadas {seasons[0]}–{seasons[1]}")


# ── Query: ajuste histórico para el análisis en tiempo real ───────────────────

def get_weather_park_context(
    home_team: str,
    weather: dict | None,
    min_games_exact: int = 12,
    min_games_temp:  int = 8,
) -> tuple[float, str]:
    """
    Retorna (adj_carreras, descripcion) según el historial en ese estadio
    bajo condiciones climáticas similares.

    adj > 0 → históricamente más carreras en estas condiciones.
    adj < 0 → históricamente menos carreras.

    Usa la DB `weather_game_history` creada por `build_weather_history()`.
    Retorna (0.0, '') si no hay suficientes datos.
    """
    info = STADIUM_INFO.get(home_team)
    is_dome = info and not info.get("open_air", True) if info else False

    with sqlite3.connect(DB_PATH) as conn:
        # Promedio general del estadio (sin filtro de clima)
        row = conn.execute("""
            SELECT AVG(runs_total), COUNT(*)
            FROM weather_game_history
            WHERE home_team = ?
        """, (home_team,)).fetchone()

        if not row or not row[0] or row[1] < 20:
            return 0.0, ""

        park_avg = row[0]
        park_n   = row[1]

        # Estadio cerrado: solo devolvemos el promedio de carreras del estadio
        # (no hay ajuste por clima, pero el contexto del parque es útil para display)
        if is_dome or not weather:
            return 0.0, ""

        # Clasificar las condiciones actuales
        temp_f    = weather.get("temp_f", 72.0)
        wind_mph  = weather.get("wind_speed_mph", 0.0)
        wind_deg  = weather.get("wind_deg", 0)
        cf_b      = weather.get("cf_bearing") or (info["cf_bearing"] if info else 0)

        wind_comp  = _calc_wind_comp(wind_deg, cf_b)
        t_bucket, w_bucket = _classify_weather(temp_f, wind_mph, wind_comp, False)

        # Intento 1: bucket exacto (temp + viento)
        row2 = conn.execute("""
            SELECT AVG(runs_total), COUNT(*)
            FROM weather_game_history
            WHERE home_team = ? AND temp_bucket = ? AND wind_bucket = ? AND is_dome = 0
        """, (home_team, t_bucket, w_bucket)).fetchone()

        if row2 and row2[0] and row2[1] >= min_games_exact:
            bucket_avg = row2[0]
            n          = row2[1]
            label      = f"{t_bucket}/{w_bucket}"
        else:
            # Intento 2: solo temperatura (más datos, menos precisión)
            row3 = conn.execute("""
                SELECT AVG(runs_total), COUNT(*)
                FROM weather_game_history
                WHERE home_team = ? AND temp_bucket = ? AND is_dome = 0
            """, (home_team, t_bucket)).fetchone()

            if not row3 or not row3[0] or row3[1] < min_games_temp:
                return 0.0, ""

            bucket_avg = row3[0]
            n          = row3[1]
            label      = t_bucket

    # Ajuste = diferencia respecto al promedio del parque, ponderada por tamaño de muestra
    weight = min(1.0, n / 25.0)
    adj    = (bucket_avg - park_avg) * weight
    adj    = max(-1.5, min(1.5, round(adj, 2)))

    if abs(adj) < 0.08:
        return 0.0, ""

    direction = "más" if adj > 0 else "menos"
    desc = (f"Historial climático [{label}]: {bucket_avg:.1f} R/G "
            f"vs {park_avg:.1f} R/G promedio en este estadio (n={n})")

    return adj, desc


def print_park_stats(home_team: str):
    """Muestra estadísticas completas de clima para un estadio."""
    with sqlite3.connect(DB_PATH) as conn:
        overall = conn.execute("""
            SELECT COUNT(*), AVG(runs_total), MIN(runs_total), MAX(runs_total)
            FROM weather_game_history
            WHERE home_team = ?
        """, (home_team,)).fetchone()

        if not overall or not overall[0]:
            print(f"  Sin datos para '{home_team}'.")
            return

        n_total, avg_total, min_r, max_r = overall
        print(f"\n=== {home_team} ===")
        print(f"  Total partidos: {n_total} | R/G promedio: {avg_total:.2f} "
              f"(min {min_r}, max {max_r})")

        print("\n  Por condición climática:")
        rows = conn.execute("""
            SELECT temp_bucket, wind_bucket, COUNT(*), AVG(runs_total)
            FROM weather_game_history
            WHERE home_team = ?
            GROUP BY temp_bucket, wind_bucket
            ORDER BY COUNT(*) DESC
        """, (home_team,)).fetchall()

        for r in rows:
            diff = (r[3] - avg_total) if r[3] and avg_total else 0
            print(f"    {r[0]:10s} / {r[1]:8s}: n={r[2]:3d}  "
                  f"avg={r[3]:.2f} R/G  ({diff:+.2f} vs promedio)")


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Historial de clima MLB")
    parser.add_argument("--seasons", type=int, default=2,
                        help="Número de temporadas a descargar (default: 2)")
    parser.add_argument("--query", type=str, default=None,
                        help="Mostrar estadísticas de un estadio (nombre del equipo local)")
    args = parser.parse_args()

    if args.query:
        setup_db()
        print_park_stats(args.query)
    else:
        build_weather_history(seasons=args.seasons)
