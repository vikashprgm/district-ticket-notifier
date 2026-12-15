import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlparse, parse_qs, urlunparse

from curl_cffi import requests

# --- Configuration (override via GitHub Secrets / Env Vars) ---
MOVIE_URL = os.environ.get(
    "MOVIE_URL",
    "https://www.district.in/movies/avengers-doomsday-movie-tickets-in-kanpur-MV176735?frmtid=Mm5dpqTqJz",
)
RESEND_API_KEY = os.environ["RESEND_API_KEY"]
TO_EMAIL = os.environ["TO_EMAIL"]
# Use "onboarding@resend.dev" if you haven't verified a custom domain on Resend yet
FROM_EMAIL = os.environ.get("FROM_EMAIL", "District Watcher <onboarding@resend.dev>")

# Optional filters (comma-separated, leave empty to track everything)
# e.g. TARGET_DATES="2026-12-17,2026-12-18"
TARGET_DATES = [d.strip() for d in os.environ.get("TARGET_DATES", "").split(",") if d.strip()]
# e.g. CINEMA_FILTER="Z Square,Rave Moti"
CINEMA_FILTER = [c.strip().lower() for c in os.environ.get("CINEMA_FILTER", "").split(",") if c.strip()]

# Set to "true" if you want an email on the very first run to test Resend
NOTIFY_ON_FIRST_RUN = os.environ.get("NOTIFY_ON_FIRST_RUN", "false").lower() == "true"

STATE_FILE = Path("seen_shows.json")

HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
}


def with_query_param(url: str, **params: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    for k, v in params.items():
        qs[k] = [v]
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


def fetch_next_data(session: requests.Session, url: str) -> dict:
    resp = session.get(url, headers=HEADERS, timeout=25)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} for {url} (possible Akamai block)")

    match = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        resp.text,
        re.DOTALL,
    )
    if not match:
        raise RuntimeError(f"__NEXT_DATA__ not found in {url}")
    return json.loads(match.group(1))


def extract_movie_session_block(next_data: dict, url: str) -> dict:
    sessions_map = (
        next_data.get("props", {})
        .get("pageProps", {})
        .get("data", {})
        .get("serverState", {})
        .get("movieSessions", {})
    )
    if not sessions_map:
        return {}

    qs = parse_qs(urlparse(url).query)
    frmtid = qs.get("frmtid", [""])[0].lower()
    if frmtid and frmtid in sessions_map:
        return sessions_map[frmtid]
    return next(iter(sessions_map.values()))


def parse_shows(block: dict) -> dict[str, dict]:
    shows: dict[str, dict] = {}
    page_data = block.get("pageData", {})
    cinemas = (page_data.get("nearbyCinemas") or []) + (page_data.get("farCinemas") or [])

    for cinema in cinemas:
        cinema_name = cinema.get("cinemaInfo", {}).get("name", "Unknown Cinema")
        if CINEMA_FILTER and not any(f in cinema_name.lower() for f in CINEMA_FILTER):
            continue

        for s in cinema.get("sessions", []):
            show_id = s.get("encSessionId") or f"{s.get('cid')}-{s.get('sid')}-{s.get('showDate')}-{s.get('showTimeText')}"
            prices = [a.get("price") for a in s.get("areas", []) if a.get("price") is not None]
            price_range = f"₹{min(prices)}–₹{max(prices)}" if prices else "N/A"

            shows[show_id] = {
                "cinema": cinema_name,
                "date": s.get("showDate", ""),
                "time": s.get("showTimeText", ""),
                "format": s.get("scrnFmt", ""),
                "audi": s.get("audi", ""),
                "label": s.get("premiumLabel", ""),
                "lang": s.get("lang", ""),
                "price": price_range,
                "avail": f"{s.get('avail', '?')}/{s.get('total', '?')}",
            }
    return shows


def fetch_all_shows() -> tuple[str, dict[str, dict]]:
    all_shows: dict[str, dict] = {}

    with requests.Session(impersonate="chrome") as session:
        first_data = fetch_next_data(session, MOVIE_URL)
        first_block = extract_movie_session_block(first_data, MOVIE_URL)

        movie_name = first_block.get("meta", {}).get("movie", {}).get("name", "Movie")
        selected_date = first_block.get("meta", {}).get("selectedShowDate", "")
        show_dates = first_block.get("meta", {}).get("showDates", [])

        if not TARGET_DATES or selected_date in TARGET_DATES:
            all_shows.update(parse_shows(first_block))

        remaining_dates = [
            d for d in show_dates
            if d != selected_date and (not TARGET_DATES or d in TARGET_DATES)
        ]

        for date_str in remaining_dates:
            time.sleep(1.2)  # polite delay between date requests
            date_url = with_query_param(MOVIE_URL, fromdate=date_str)
            data = fetch_next_data(session, date_url)
            block = extract_movie_session_block(data, date_url)
            all_shows.update(parse_shows(block))

    return movie_name, all_shows


def send_email(movie_name: str, new_shows: dict[str, dict]) -> None:
    grouped: dict[tuple[str, str], list[dict]] = {}
    for s in new_shows.values():
        grouped.setdefault((s["date"], s["cinema"]), []).append(s)

    rows_html = []
    for (date_str, cinema), items in sorted(grouped.items()):
        items.sort(key=lambda x: x["time"])
        show_lines = "".join(
            f"<li><b>{i['time']}</b> — {i['format']} ({i['lang']}) | {i['audi']} "
            f"{('· ' + i['label']) if i['label'] else ''} | {i['price']} "
            f"({i['avail']} seats)</li>"
            for i in items
        )
        rows_html.append(f"<h3>{date_str} — {cinema}</h3><ul>{show_lines}</ul>")

    html = f"""
    <h2>New shows listed for {movie_name} ({len(new_shows)} new)</h2>
    <p><a href="{MOVIE_URL}">Book on District.in &rarr;</a></p>
    {''.join(rows_html)}
    """

    resp = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "from": FROM_EMAIL,
            "to": [TO_EMAIL],
            "subject": f"🎬 {len(new_shows)} new show(s) for {movie_name}",
            "html": html,
        },
        timeout=15,
    )
    if resp.status_code >= 300:
        raise RuntimeError(f"Resend API error {resp.status_code}: {resp.text}")
    print(f"Email sent via Resend: {resp.json()}")


def main() -> None:
    is_first_run = not STATE_FILE.exists()
    seen_ids: set[str] = set(json.loads(STATE_FILE.read_text())) if not is_first_run else set()

    movie_name, current_shows = fetch_all_shows()
    print(f"Fetched {len(current_shows)} total shows for {movie_name}")

    new_shows = {sid: info for sid, info in current_shows.items() if sid not in seen_ids}

    if not new_shows:
        print("No new shows detected.")
        return

    print(f"Detected {len(new_shows)} new show(s).")

    if not is_first_run or NOTIFY_ON_FIRST_RUN:
        send_email(movie_name, new_shows)
    else:
        print("First run: seeding seen_shows.json without emailing (set NOTIFY_ON_FIRST_RUN=true to override).")

    updated_seen = sorted(seen_ids | set(current_shows.keys()))
    STATE_FILE.write_text(json.dumps(updated_seen, indent=2) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
