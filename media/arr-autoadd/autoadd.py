import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import http.client
import xml.etree.ElementTree as ET

POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
STATE_FILE = os.environ.get("STATE_FILE", "/state/notified.json")
SIGNAL_API_URL = os.environ.get("SIGNAL_API_URL", "")
SIGNAL_NUMBER = os.environ.get("SIGNAL_NUMBER", "")
SIGNAL_RECIPIENT = os.environ.get("SIGNAL_RECIPIENT", SIGNAL_NUMBER)


def log(*args):
    print(time.strftime("%F %T"), *args, flush=True)


def norm(title):
    t = unicodedata.normalize("NFKD", title or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = t.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "", t)


class Arr:
    def __init__(self, name, url, config_xml):
        self.name = name
        self.url = url.rstrip("/")
        self.key = ET.parse(config_xml).getroot().findtext("ApiKey") or ""

    def call(self, method, path, params=None, body=None):
        url = f"{self.url}/api/v3/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-Api-Key", self.key)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None

    def queue(self, unknown_flag):
        records, page = [], 1
        while True:
            d = self.call("GET", "queue", {"page": page, "pageSize": 200, unknown_flag: "true"}) or {}
            d.setdefault("records", [])
            records += d["records"]
            if len(records) >= d.get("totalRecords", 0) or not d["records"]:
                return records
            page += 1

    def refresh_downloads(self):
        self.call("POST", "command", body={"name": "RefreshMonitoredDownloads"})


def decide_movie(radarr, release):
    info = (radarr.call("GET", "parse", {"title": release}) or {}).get("parsedMovieInfo") or {}
    titles = [t for t in info.get("movieTitles") or [] if t]
    year = info.get("year") or 0
    if not titles:
        return "ask", None, "could not read a film title from the release name"
    if not year:
        return "ask", None, f"no year in the release name for '{titles[0]}'"
    wanted = {norm(t) for t in titles} - {""}
    if not wanted:
        return "ask", None, f"can't compare the title '{titles[0]}'"
    found = radarr.call("GET", "movie/lookup", {"term": f"{titles[0]} {year}"}) or []
    matches = []
    for m in found:
        names = {norm(m.get("title")), norm(m.get("originalTitle"))}
        names |= {norm(a.get("title")) for a in m.get("alternateTitles") or []}
        if m.get("year") == year and wanted & names:
            matches.append(m)
    if len(matches) == 1:
        m = matches[0]
        return "add", m, f"{m['title']} ({m['year']})"
    if not matches:
        return "ask", None, f"no film called '{titles[0]}' from {year} found"
    listed = ", ".join(f"{m['title']} ({m['year']}, tmdb {m['tmdbId']})" for m in matches[:4])
    return "ask", None, f"{len(matches)} films match '{titles[0]}' {year}: {listed}"


def decide_series(sonarr, release):
    info = (sonarr.call("GET", "parse", {"title": release}) or {}).get("parsedEpisodeInfo") or {}
    title = info.get("seriesTitle")
    if not title:
        return "ask", None, "could not read a series title from the release name"
    year = 0
    m = re.match(r"^(.*?)[ .(]+((?:19|20)\d{2})\)?$", title)
    bare = title
    if m and m.group(1).strip():
        bare, year = m.group(1).strip(), int(m.group(2))
    if not norm(bare):
        return "ask", None, f"can't compare the title '{title}'"
    found = sonarr.call("GET", "series/lookup", {"term": title}) or []
    matches = []
    for s in found:
        names = {norm(s.get("title"))}
        names |= {norm(a.get("title")) for a in s.get("alternateTitles") or []}
        full = norm(title) in names or norm(f"{s.get('title')} {s.get('year')}") == norm(title)
        with_year = year and norm(bare) in names and s.get("year") == year
        if full or with_year:
            matches.append(s)
    if len(matches) == 1:
        s = matches[0]
        return "add", s, f"{s['title']} ({s.get('year')})"
    if not matches:
        return "ask", None, f"no series called '{title}' found"
    listed = ", ".join(f"{s['title']} ({s.get('year')}, tvdb {s['tvdbId']})" for s in matches[:4])
    return "ask", None, f"{len(matches)} series match '{title}': {listed}"


def add_movie(radarr, movie):
    movie = dict(movie)
    movie.update(
        rootFolderPath=os.environ.get("RADARR_ROOT", "/data/movies"),
        qualityProfileId=int(os.environ.get("RADARR_PROFILE", "1")),
        monitored=True,
        minimumAvailability="released",
        tags=[],
        addOptions={"searchForMovie": False, "monitor": "movieOnly"},
    )
    radarr.call("POST", "movie", body=movie)


def add_series(sonarr, series):
    series = dict(series)
    series.update(
        rootFolderPath=os.environ.get("SONARR_ROOT", "/data/tv"),
        qualityProfileId=int(os.environ.get("SONARR_PROFILE", "1")),
        monitored=True,
        seasonFolder=True,
        seriesType="standard",
        monitorNewItems="all",
        tags=[],
        addOptions={
            "monitor": "future",
            "searchForMissingEpisodes": False,
            "searchForCutoffUnmetEpisodes": False,
        },
    )
    sonarr.call("POST", "series", body=series)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


def signal(message):
    if DRY_RUN or not (SIGNAL_API_URL and SIGNAL_NUMBER):
        log("signal (not sent):", message.replace("\n", " | "))
        return True
    body = {"number": SIGNAL_NUMBER, "recipients": [SIGNAL_RECIPIENT], "message": message}
    req = urllib.request.Request(
        SIGNAL_API_URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        return True
    except (urllib.error.URLError, OSError) as e:
        log("signal send failed:", e)
        return False


def notify_once(state, key, message):
    if key in state:
        return
    log("needs attention:", message.replace("\n", " | "))
    if signal(message):
        state[key] = int(time.time())
        save_state(state)


def blocked_reason(record):
    parts = []
    for sm in record.get("statusMessages") or []:
        parts += sm.get("messages") or ([sm["title"]] if sm.get("title") else [])
    if record.get("errorMessage"):
        parts.append(record["errorMessage"])
    return "; ".join(dict.fromkeys(parts)) or "import blocked"


def process(arr, kind, unknown_flag, id_field, decide, add, state):
    seen, handled, added = set(), set(), False
    for r in arr.queue(unknown_flag):
        did = r.get("downloadId") or f"queue-{r['id']}"
        key = f"{arr.name}:{did}"
        seen.add(key)
        if did in handled:
            continue
        handled.add(did)
        title = r["title"]
        if not r.get(id_field):
            try:
                action, item, detail = decide(arr, title)
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError) as e:
                log(f"{arr.name}: lookup failed for {title}: {e}")
                continue
            if action == "add":
                log(f"{arr.name}: adding {detail} for {title}" + (" (dry run)" if DRY_RUN else ""))
                if not DRY_RUN:
                    try:
                        add(arr, item)
                        added = True
                    except urllib.error.HTTPError as e:
                        try:
                            reason = e.read().decode(errors="replace")[:300]
                        except (http.client.HTTPException, OSError):
                            reason = str(e)
                        notify_once(state, key, f"{arr.name}: could not add {detail} for\n{title}\n{reason}")
            else:
                notify_once(state, key, f"{arr.name}: can't auto-add this {kind}, add it by hand:\n{title}\n{detail}")
        elif r.get("trackedDownloadState") == "importBlocked":
            notify_once(state, key, f"{arr.name}: import blocked, needs a manual import:\n{title}\n{blocked_reason(r)}")
    if added:
        arr.refresh_downloads()
    return seen


def run_once(radarr, sonarr, state):
    seen = set()
    for args in (
        (radarr, "film", "includeUnknownMovieItems", "movieId", decide_movie, add_movie),
        (sonarr, "series", "includeUnknownSeriesItems", "seriesId", decide_series, add_series),
    ):
        try:
            seen |= process(*args, state)
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError) as e:
            log(f"{args[0].name}: pass failed: {e}")
            seen |= {k for k in state if k.startswith(args[0].name + ":")}
    stale = [k for k in state if k not in seen]
    if stale:
        for k in stale:
            del state[k]
        save_state(state)


def main():
    radarr = Arr("Radarr", os.environ.get("RADARR_URL", "http://radarr:7878"),
                 os.environ.get("RADARR_CONFIG", "/keys/radarr.xml"))
    sonarr = Arr("Sonarr", os.environ.get("SONARR_URL", "http://sonarr:8989"),
                 os.environ.get("SONARR_CONFIG", "/keys/sonarr.xml"))

    if len(sys.argv) >= 3 and sys.argv[1] == "--check":
        for release in sys.argv[2:]:
            for arr, decide in ((radarr, decide_movie), (sonarr, decide_series)):
                action, _, detail = decide(arr, release)
                print(f"{arr.name:6} {action:4} {detail}")
        return

    state = load_state()
    if "--once" in sys.argv:
        run_once(radarr, sonarr, state)
        return
    log(f"arr-autoadd started, polling every {POLL_SECONDS}s" + (" (dry run)" if DRY_RUN else ""))
    while True:
        run_once(radarr, sonarr, state)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
