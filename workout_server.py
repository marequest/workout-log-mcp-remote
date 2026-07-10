"""
workout-log MCP server v3 — REMOTE
==================================
Streamable HTTP transport + Supabase storage.
Radi kao web servis: Claude mu pristupa preko URL-a sa bilo kog uređaja.

Env varijable (obavezne):
  SUPABASE_URL          npr. https://abcdefgh.supabase.co
  SUPABASE_SERVICE_KEY  service_role ključ (NIKAD anon/public u ovom serveru)
  MCP_SECRET            dugačak random string; postaje deo URL putanje
  PORT                  daje hosting (Railway/Render) automatski
"""

import calendar
import os
import threading
import time
from datetime import date, datetime

import httpx
from pydantic import BaseModel, Field
from starlette.responses import PlainTextResponse
from supabase import create_client

from mcp.server.fastmcp import FastMCP

SECRET = os.environ.get("MCP_SECRET", "")
if not SECRET or len(SECRET) < 16:
    raise RuntimeError("Postavi MCP_SECRET env varijablu (min 16 znakova, npr. `openssl rand -hex 24`).")

mcp = FastMCP(
    "workout-log",
    host="0.0.0.0",
    port=int(os.environ.get("PORT", 8000)),
    streamable_http_path=f"/{SECRET}/mcp",  # tajna putanja = minimalan auth
    stateless_http=True,
)

DAY_HEADERS = ["Pon", "Uto", "Sre", "Čet", "Pet", "Sub", "Ned"]

# ── Budni prozor: posle svakog korišćenja server sam sebe drži budnim ──
KEEP_AWAKE_HOURS = float(os.environ.get("KEEP_AWAKE_HOURS", "2"))
_awake_until = 0.0


def _touch() -> None:
    """Produži budni prozor — zove se na početku svakog alata."""
    global _awake_until
    _awake_until = time.time() + KEEP_AWAKE_HOURS * 3600


def _keepalive_loop() -> None:
    """Na svakih 10 min pingni sopstveni javni URL dok traje budni prozor.
    Dolazni zahtev resetuje Renderov idle tajmer -> server ne zaspi."""
    base_url = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not base_url:
        return  # lokalno pokretanje: nema šta da se održava budnim
    while True:
        time.sleep(600)
        if time.time() < _awake_until:
            try:
                httpx.get(f"{base_url}/health", timeout=30)
            except Exception:
                pass  # neuspeo ping nije razlog za rušenje servera


@mcp.custom_route("/health", methods=["GET"])
async def health(request):
    return PlainTextResponse("ok")


_client = None


def _db():
    """Lenja inicijalizacija Supabase klijenta, sa jasnom greškom ako env fali."""
    global _client
    if _client is None:
        url = os.environ.get("SUPABASE_URL")
        key = os.environ.get("SUPABASE_SERVICE_KEY")
        if not url or not key:
            raise RuntimeError("Postavi SUPABASE_URL i SUPABASE_SERVICE_KEY env varijable.")
        _client = create_client(url, key)
    return _client


class Exercise(BaseModel):
    name: str = Field(description="Ime vežbe, npr. 'bench press'")
    sets: int = Field(description="Broj serija", gt=0)
    reps: int = Field(description="Ponavljanja po seriji", gt=0)
    weight_kg: float = Field(default=0, description="Kilaža; 0 za bodyweight")


def daysinm(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


@mcp.tool()
def log_workout(
    workout_type: str,
    duration_minutes: int,
    exercises: list[Exercise] = [],
    notes: str = "",
    workout_date: str = "",
) -> str:
    """Upisuje odrađen trening u dnevnik, sa opcionim spiskom vežbi.

    Args:
        workout_type: Tip treninga: "push", "pull", "legs", "cardio", "ples"...
        duration_minutes: Trajanje u minutima (> 0).
        exercises: Lista vežbi (name, sets, reps, weight_kg). Može prazna.
        notes: Opciona beleška.
        workout_date: YYYY-MM-DD. Prazno = danas.
    """
    _touch()
    if duration_minutes <= 0:
        return "Greška: duration_minutes mora biti veći od 0."
    if workout_date:
        try:
            _parse_date(workout_date)
        except ValueError:
            return f"Greška: '{workout_date}' nije YYYY-MM-DD (npr. 2026-07-09)."
    else:
        workout_date = date.today().isoformat()

    _db().table("workouts").insert({
        "date": workout_date,
        "type": workout_type.lower().strip(),
        "duration_minutes": duration_minutes,
        "notes": notes,
        "exercises": [e.model_dump() for e in exercises],
    }).execute()

    ex_info = f", {len(exercises)} vežbi" if exercises else ""
    return f"Upisano: {workout_type} ({duration_minutes} min{ex_info}) za {workout_date}."


@mcp.tool()
def month_view(year: int = 0, month: int = 0) -> str:
    """Mesečni pregled: kalendar sa precrtanim danima kad je trening odrađen,
    ispod tabela vežbi za svaki taj dan. Vrati korisniku NEIZMENJEN markdown.

    Args:
        year: Godina, npr. 2026. 0 = tekuća.
        month: Mesec 1-12. 0 = tekući.
    """
    _touch()
    today = date.today()
    year = year or today.year
    month = month or today.month
    start = date(year, month, 1).isoformat()
    end = date(year + (month == 12), month % 12 + 1, 1).isoformat()

    rows = (
        _db().table("workouts").select("*")
        .gte("date", start).lt("date", end)
        .order("date").execute().data
    )
    trained_days = {_parse_date(r["date"]).day for r in rows}
    nutri = (
        _db().table("nutrition").select("*")
        .gte("date", start).lt("date", end).execute().data
    )
    NUTRI_EMOJI = {"zdrava": "🥗", "okej": "😐", "nezdrava": "🍔"}
    nutri_by_day = {_parse_date(n["date"]).day: NUTRI_EMOJI[n["quality"]] for n in nutri}

    out = [f"## {calendar.month_name[month]} {year}", ""]
    out.append("| " + " | ".join(DAY_HEADERS) + " |")
    out.append("|" + "---|" * 7)
    for week in calendar.Calendar(firstweekday=0).monthdayscalendar(year, month):
        cells = []
        for d in week:
            if d == 0:
                cells.append(" ")
            elif d in trained_days:
                cells.append(f"~~{d}~~ 💪{nutri_by_day.get(d, '')}")
            else:
                cells.append(f"{d}{nutri_by_day.get(d, '')}")
        out.append("| " + " | ".join(cells) + " |")

    total_min = sum(r["duration_minutes"] for r in rows)
    q_count = {}
    for n in nutri:
        q_count[n["quality"]] = q_count.get(n["quality"], 0) + 1
    nutri_line = ", ".join(f"{NUTRI_EMOJI[q]} {q}: {c}" for q, c in q_count.items())
    phase = nutri[-1]["phase"] if nutri else None
    out += ["", f"**{len(rows)} treninga, {total_min} min ukupno.**"]
    if nutri:
        out.append(f"Ishrana ({phase}): {nutri_line} — {len(nutri)}/{daysinm(year, month)} dana zabeleženo.")

    for r in rows:
        day = _parse_date(r["date"])
        out.append("")
        header = f"### {day.day}.{day.month}. — {r['type']} ({r['duration_minutes']} min)"
        if r.get("notes"):
            header += f" — _{r['notes']}_"
        out.append(header)
        exercises = r.get("exercises") or []
        if exercises:
            out.append("| Vežba | Setovi | Reps | Kg |")
            out.append("|---|---|---|---|")
            for ex in exercises:
                kg = ex["weight_kg"] if ex["weight_kg"] else "BW"
                out.append(f"| {ex['name']} | {ex['sets']} | {ex['reps']} | {kg} |")
        else:
            out.append("_(bez zabeleženih vežbi)_")

    return "\n".join(out)


@mcp.tool()
def exercise_progress(exercise_name: str, limit: int = 10) -> str:
    """Istorija jedne vežbe kroz vreme i da li ima napretka
    (poredi poslednji put sa pretposlednjim: kilaža i volumen).

    Args:
        exercise_name: Ime vežbe; traži se kao podstring, npr. "bench".
        limit: Koliko poslednjih unosa prikazati.
    """
    _touch()
    needle = exercise_name.lower().strip()
    rows = _db().table("workouts").select("date, exercises").order("date").execute().data

    history = []
    for r in rows:
        for ex in r.get("exercises") or []:
            if needle in ex["name"].lower():
                history.append({"date": r["date"], **ex})

    if not history:
        known = sorted({ex["name"] for r in rows for ex in r.get("exercises") or []})
        if known:
            return f"Nema unosa za '{exercise_name}'. Zabeležene vežbe: {', '.join(known)}."
        return "Nema nijedne zabeležene vežbe. Koristi log_workout sa listom exercises."

    recent = history[-limit:]
    out = [f"## Napredak: {recent[-1]['name']}", ""]
    out.append("| Datum | Setovi | Reps | Kg | Volumen |")
    out.append("|---|---|---|---|---|")
    for h in recent:
        vol = round(h["sets"] * h["reps"] * (h["weight_kg"] or 0))
        out.append(f"| {h['date']} | {h['sets']} | {h['reps']} | {h['weight_kg'] or 'BW'} | {vol or '—'} |")

    if len(history) >= 2:
        last, prev = history[-1], history[-2]
        d_kg = last["weight_kg"] - prev["weight_kg"]
        d_vol = (last["sets"] * last["reps"] * (last["weight_kg"] or 0)) - (
            prev["sets"] * prev["reps"] * (prev["weight_kg"] or 0)
        )
        if d_kg > 0:
            verdict = f"📈 Napredak: +{d_kg:g} kg u odnosu na prošli put ({prev['date']})."
        elif d_kg == 0 and d_vol > 0:
            verdict = f"📈 Ista kilaža, volumen +{d_vol:g} — napredak."
        elif d_kg == 0 and d_vol == 0:
            verdict = "➡️ Isto kao prošli put. Probaj +2.5 kg ili +1 rep."
        else:
            verdict = f"📉 Manje nego prošli put ({prev['date']}) — bitan je trend."
        out += ["", verdict]

    return "\n".join(out)


@mcp.tool()
def list_workouts(workout_type: str = "", limit: int = 10) -> str:
    """Vraća poslednje treninge, najnoviji prvi.

    Args:
        workout_type: Opcioni filter po tipu. Prazno = svi.
        limit: Maksimalan broj rezultata.
    """
    _touch()
    q = _db().table("workouts").select("*").order("date", desc=True).limit(limit)
    if workout_type:
        q = q.eq("type", workout_type.lower().strip())
    rows = q.execute().data
    if not rows:
        return "Nema treninga za taj filter. Koristi log_workout da upišeš trening."
    lines = []
    for r in rows:
        ex_count = len(r.get("exercises") or [])
        lines.append(
            f"- {r['date']} | {r['type']} | {r['duration_minutes']} min"
            + (f" | {ex_count} vežbi" if ex_count else "")
            + (f" | {r['notes']}" if r.get("notes") else "")
        )
    return "\n".join(lines)


@mcp.tool()
def log_nutrition(phase: str, quality: str, day: str = "") -> str:
    """Beleži ishranu za dan: faza (cut/maintain/bulk) i kvalitet (zdrava/okej/nezdrava).
    Jedan zapis po danu — ponovni upis za isti dan pregazi stari.

    Args:
        phase: "cut", "maintain" ili "bulk".
        quality: "zdrava", "okej" ili "nezdrava".
        day: YYYY-MM-DD. Prazno = danas.
    """
    _touch()
    phase, quality = phase.lower().strip(), quality.lower().strip()
    if phase not in ("cut", "maintain", "bulk"):
        return "Greška: phase mora biti cut, maintain ili bulk."
    if quality not in ("zdrava", "okej", "nezdrava"):
        return "Greška: quality mora biti zdrava, okej ili nezdrava."
    day = day or date.today().isoformat()
    _db().table("nutrition").upsert(
        {"date": day, "phase": phase, "quality": quality}, on_conflict="date"
    ).execute()
    return f"Ishrana za {day}: {quality} ({phase})."


@mcp.tool()
def log_weight(kg: float, day: str = "") -> str:
    """Beleži telesnu težinu za dan (jedan zapis po danu, ponovni upis pregazi).

    Args:
        kg: Telesna težina u kilogramima.
        day: YYYY-MM-DD. Prazno = danas.
    """
    _touch()
    if kg <= 0:
        return "Greška: kg mora biti veće od 0."
    day = day or date.today().isoformat()
    _db().table("body_weight").upsert(
        {"date": day, "kg": kg}, on_conflict="date"
    ).execute()
    return f"Telesna težina za {day}: {kg} kg."


@mcp.tool()
def log_benchmark(
    exercise: str,
    weight_kg: float = 0,
    reps: int = 0,
    duration_seconds: int = 0,
    note: str = "",
    day: str = "",
) -> str:
    """Beleži maksimum/test snage za vežbu (npr. max zgibovi, 1RM čučanj, max plank).
    Nepopunjena polja se ignorišu — upiši samo ono što je mereno.

    Args:
        exercise: Ime vežbe, npr. "zgibovi", "bench press", "plank".
        weight_kg: Kilaža ako je vežba sa tegom.
        reps: Broj ponavljanja ako je merenje po reps.
        duration_seconds: Trajanje u sekundama (npr. plank).
        note: Opciona beleška.
        day: YYYY-MM-DD. Prazno = danas.
    """
    _touch()
    day = day or date.today().isoformat()
    _db().table("benchmarks").insert({
        "date": day, "exercise": exercise.lower().strip(),
        "weight_kg": weight_kg, "reps": reps,
        "duration_seconds": duration_seconds, "note": note,
    }).execute()
    return f"Benchmark upisan: {exercise} za {day}."


@mcp.tool()
def progress_report() -> str:
    """Izveštaj o napretku: za svaku benchmark vežbu poredi početno i poslednje
    stanje, plus trend telesne težine. Vrati korisniku NEIZMENJEN markdown."""
    _touch()
    rows = _db().table("benchmarks").select("*").order("date").execute().data
    if not rows:
        return "Nema benchmarkova. Upiši ih sa log_benchmark."

    by_ex: dict[str, list] = {}
    for r in rows:
        by_ex.setdefault(r["exercise"], []).append(r)

    out = ["## Napredak od početnog stanja", ""]
    out.append("| Vežba | Početak | Sada | Promena |")
    out.append("|---|---|---|---|")
    for ex, hist in sorted(by_ex.items()):
        first, last = hist[0], hist[-1]

        def fmt(r):
            parts = []
            if r["weight_kg"]: parts.append(f"{r['weight_kg']:g} kg")
            if r["reps"]: parts.append(f"{r['reps']} reps")
            if r["duration_seconds"]: parts.append(f"{r['duration_seconds']} s")
            return " × ".join(parts) or "—"

        if len(hist) == 1:
            delta = "još nema novog merenja"
        else:
            d_kg = last["weight_kg"] - first["weight_kg"]
            d_reps = last["reps"] - first["reps"]
            d_sec = last["duration_seconds"] - first["duration_seconds"]
            main = d_kg if first["weight_kg"] else (d_sec if first["duration_seconds"] else d_reps)
            unit = "kg" if first["weight_kg"] else ("s" if first["duration_seconds"] else "reps")
            delta = f"{'📈 +' if main > 0 else '📉 ' if main < 0 else '➡️ '}{main:g} {unit}" if main else "➡️ isto"
        flag = " ⚠️" if "slaba" in (first.get("note") or "") else ""
        out.append(f"| {ex}{flag} | {fmt(first)} | {fmt(last)} | {delta} |")

    weights = _db().table("body_weight").select("*").order("date").execute().data
    if weights:
        w_first, w_last = weights[0], weights[-1]
        out += ["", f"**Telesna težina:** {w_first['kg']} kg ({w_first['date']}) → {w_last['kg']} kg ({w_last['date']})."]

    out += ["", "_⚠️ = označena slaba tačka. Novi max upisuješ sa log_benchmark._"]
    return "\n".join(out)


@mcp.tool()
def export_data(days: int = 120) -> str:
    """Vraća sirove podatke kao JSON (za UI aplikaciju, ne za prikaz korisniku):
    treninzi, ishrana, telesna težina i benchmarkovi za poslednjih N dana.

    Args:
        days: Broj dana unazad za treninge/ishranu/težinu (benchmarkovi idu svi).
    """
    _touch()
    import json as _json
    from datetime import timedelta
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    db = _db()
    return _json.dumps({
        "workouts": db.table("workouts").select("date,type,duration_minutes,notes,exercises").gte("date", cutoff).order("date").execute().data,
        "nutrition": db.table("nutrition").select("date,phase,quality").gte("date", cutoff).order("date").execute().data,
        "weight": db.table("body_weight").select("date,kg").gte("date", cutoff).order("date").execute().data,
        "benchmarks": db.table("benchmarks").select("date,exercise,weight_kg,reps,duration_seconds,note").order("date").execute().data,
    }, ensure_ascii=False)


def main() -> None:
    threading.Thread(target=_keepalive_loop, daemon=True).start()
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
