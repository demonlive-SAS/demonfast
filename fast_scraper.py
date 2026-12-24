#!/usr/bin/env python3
"""Scrape Tubi + Roku live TV into fast.m3u8 and fast.xml.gz (personal use)."""
import gzip
import os
import re
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from playwright.sync_api import sync_playwright

M3U_FILE = "fast.m3u8"
EPG_FILE = "fast.xml.gz"
GROUP = "Fast Roku/Tubi"
TUBI_SUFFIX = " (Tubi)"
ROKU_SUFFIX = " (Roku)"

TUBI_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
TUBI_BATCH = 100
TUBI_ENDPOINTS = [
    "https://tubitv.com/oz/epg/programming?content_id={ids}",
    "https://epg-cdn.production-public.tubi.io/content/epg/programming"
    "?platform=web&device_id={device}&lookahead=1&content_id={ids}",
]

ROKU_BASE = "https://app.roku.com"
ROKU_CONTENT = ("https://content.sr.roku.com/content/v1/roku-trc/{}"
                "?featureInclude=linearSchedule")
ROKU_DELAY = 0.3
ROKU_LIMIT = int(os.getenv("ROKU_LIMIT") or "0")  # e.g. 10 for a test run


# ---------- shared helpers ----------

def clean(text):
    """Remove control characters and collapse whitespace."""
    text = re.sub(r"[\x00-\x1f]+", " ", str(text or ""))
    return " ".join(text.split())


def attr(text):
    """Make text safe inside a quoted M3U attribute."""
    return clean(text).replace('"', "'")


def parse_time(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp.astimezone(timezone.utc)


def xmltv_time(stamp):
    return stamp.strftime("%Y%m%d%H%M%S +0000")


def programme(start, stop, title, sub="", desc=""):
    return {"start": xmltv_time(start), "stop": xmltv_time(stop),
            "title": clean(title), "sub": clean(sub), "desc": clean(desc)}


# ---------- Tubi ----------

def tubi_ids(page):
    seen = set()

    def on_request(request):
        if "epg" in request.url:
            for group in re.findall(r"content_id=([\d,%C]+)", request.url):
                seen.update(re.findall(r"\d+", group.replace("%2C", ",")))

    page.on("request", on_request)
    page.goto("https://tubitv.com/live", wait_until="domcontentloaded",
              timeout=90000)
    page.wait_for_timeout(10000)

    ids = page.evaluate("""() => {
        const map = window.__data?.epg?.contentIdsByContainer || {};
        return Object.values(map).flat()
            .flatMap(c => c.contents || [c]).map(String);
    }""")
    ids = {i for i in ids if i.isdigit()} | seen

    if not ids:  # fallback: pull IDs out of the raw HTML
        for block in re.findall(r'"contents":\s*\[([^\]]*)\]', page.content()):
            ids.update(re.findall(r"\d{5,}", block))
    return sorted(ids)


def tubi_rows(context, ids):
    device = str(uuid.uuid4())
    rows = {}
    for start in range(0, len(ids), TUBI_BATCH):
        chunk = ",".join(ids[start:start + TUBI_BATCH])
        for template in TUBI_ENDPOINTS:
            url = template.format(ids=chunk, device=device)
            try:
                response = context.request.get(url, timeout=60000)
                if not response.ok:
                    print(f"Tubi HTTP {response.status}: {url[:80]}")
                    continue
                data = response.json().get("rows", [])
            except Exception as error:
                print(f"Tubi request failed: {error}")
                continue
            if data:
                for row in data:
                    rows[str(row.get("content_id"))] = row
                break
    return rows


def scrape_tubi(browser):
    context = browser.new_context(user_agent=TUBI_UA, locale="en-US",
                                  timezone_id="America/Chicago")
    try:
        ids = tubi_ids(context.new_page())
        print(f"Tubi: found {len(ids)} channel IDs")
        rows = tubi_rows(context, ids)
    finally:
        context.close()

    channels = []
    for cid, row in rows.items():
        resources = row.get("video_resources") or []
        stream = next((r["manifest"]["url"] for r in resources
                       if (r.get("manifest") or {}).get("url")), None)
        title = clean(row.get("title"))
        if not stream or not title:
            continue
        images = row.get("images") or {}
        logo = images.get("thumbnail") or images.get("poster") or ""
        if isinstance(logo, list):
            logo = logo[0] if logo else ""
        programmes = []
        for p in row.get("programs") or []:
            try:
                programmes.append(programme(
                    parse_time(p["start_time"]), parse_time(p["end_time"]),
                    p.get("title") or title, p.get("episode_title"),
                    p.get("description")))
            except (KeyError, ValueError, AttributeError):
                continue
        channels.append({"id": f"tubi-{cid}", "name": title + TUBI_SUFFIX,
                         "logo": logo, "url": stream,
                         "programmes": programmes})
    return channels


# ---------- Roku ----------

def walk(node):
    """Yield every dict in a JSON tree."""
    if isinstance(node, dict):
        yield node
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            yield from walk(item)


def find_first(node, key):
    return next((d[key] for d in walk(node) if d.get(key)), None)


def find_stations(data):
    stations = {}
    for d in walk(data):
        s = d.get("station")
        if isinstance(s, dict):
            sid = (s.get("meta") or {}).get("id") or s.get("id")
            if sid and s.get("title"):
                stations[sid] = {"node": d, "station": s}
    return stations


def roku_logo(node):
    for d in walk(node):
        for key in ("path", "url"):
            v = d.get(key)
            if (isinstance(v, str) and v.startswith("http")
                    and ("image" in v or re.search(r"\.(png|jpe?g|webp)", v))):
                return v
    return ""


def roku_get(request, path):
    r = request.get(ROKU_BASE + path, timeout=30000)
    if not r.ok or "json" not in r.headers.get("content-type", ""):
        raise RuntimeError(f"GET {path[:80]} -> HTTP {r.status}, not JSON")
    return r.json()


def roku_station_list(request):
    for path in ("/api/v4/epg", "/api/v2/epg"):
        try:
            stations = find_stations(roku_get(request, path))
            if stations:
                return list(stations.items())
            print(f"Roku {path}: no stations recognised")
        except Exception as error:
            print(f"Roku: {error}")
    raise RuntimeError("could not read the Roku channel list")


def roku_stream(request, csrf, sid, details):
    option = (find_first(details, "viewOptions") or [{}])[0]
    body = {"rokuId": sid, "mediaFormat": "m3u", "drmType": "widevine",
            "quality": "fhd",
            "providerId": option.get("providerId", "rokuavod")}
    if option.get("playId"):
        body["playId"] = option["playId"]
    r = request.post(ROKU_BASE + "/api/v3/playback", data=body,
                     headers={"csrf-token": csrf}, timeout=30000)
    if not r.ok:
        raise RuntimeError(f"playback HTTP {r.status}")
    result = r.json()
    if result.get("drm"):
        return None  # DRM protected: skipped on purpose
    return result.get("url")


def roku_programmes(*sources):
    seen = {}
    for source in sources:
        for d in walk(source):
            for item in d.get("linearSchedule") or []:
                if not item.get("date") or not item.get("duration"):
                    continue
                start = parse_time(item["date"])
                c = item.get("content") or {}
                seen[start] = programme(
                    start, start + timedelta(seconds=int(item["duration"])),
                    c.get("title") or "No information",
                    c.get("episodeTitle"), c.get("description"))
    return [seen[k] for k in sorted(seen)]


def scrape_roku(browser):
    context = browser.new_context(locale="en-US",
                                  timezone_id="America/New_York")
    try:
        page = context.new_page()
        page.goto(ROKU_BASE + "/", wait_until="domcontentloaded",
                  timeout=60000)
        page.wait_for_timeout(4000)  # let cookies settle

        request = context.request
        csrf = roku_get(request, "/api/v1/csrf")["csrf"]
        stations = roku_station_list(request)
        if ROKU_LIMIT:
            stations = stations[:ROKU_LIMIT]
        print(f"Roku: found {len(stations)} stations")

        channels, failed = [], 0
        for i, (sid, entry) in enumerate(stations, 1):
            title = clean(entry["station"]["title"])
            try:
                if i % 100 == 0:
                    csrf = roku_get(request, "/api/v1/csrf")["csrf"]
                details = roku_get(
                    request, "/api/v2/homescreen/content/"
                    + quote(ROKU_CONTENT.format(sid), safe=""))
                url = roku_stream(request, csrf, sid, details)
                if url:
                    channels.append({
                        "id": str(sid), "name": title + ROKU_SUFFIX,
                        "logo": roku_logo(entry["station"]), "url": url,
                        "programmes": roku_programmes(entry["node"], details),
                    })
            except Exception as error:
                failed += 1
                print(f"Roku [{i}] {title}: {error}")
            time.sleep(ROKU_DELAY)
    finally:
        context.close()

    if failed > len(stations) / 2:
        raise RuntimeError(f"too many Roku failures ({failed})")
    return channels


# ---------- previous output (fallback) ----------

def load_previous(suffix):
    """Reload one source's channels from the last run, if the files exist."""
    try:
        with open(M3U_FILE, encoding="utf-8") as f:
            lines = f.read().splitlines()
        with gzip.open(EPG_FILE, "rb") as f:
            tv = ET.parse(f).getroot()
    except (OSError, ET.ParseError):
        return []

    channels = {}
    for info, url in zip(lines, lines[1:]):
        match = re.match(r'#EXTINF:-1 tvg-id="([^"]*)" tvg-name="([^"]*)" '
                         r'tvg-logo="([^"]*)"', info)
        if match and match[2].endswith(suffix):
            cid, name, logo = match.groups()
            channels[cid] = {"id": cid, "name": name, "logo": logo,
                             "url": url, "programmes": []}
    for p in tv.findall("programme"):
        channel = channels.get(p.get("channel"))
        if channel:
            channel["programmes"].append({
                "start": p.get("start"), "stop": p.get("stop"),
                "title": p.findtext("title", ""),
                "sub": p.findtext("sub-title", ""),
                "desc": p.findtext("desc", "")})
    return list(channels.values())


# ---------- output ----------

def write_m3u(channels):
    repo = os.getenv("GITHUB_REPOSITORY")
    branch = os.getenv("GITHUB_REF_NAME", "main")
    epg = (f"https://raw.githubusercontent.com/{repo}/{branch}/{EPG_FILE}"
           if repo else EPG_FILE)
    lines = [f'#EXTM3U url-tvg="{epg}"']
    for c in channels:
        name = attr(c["name"])
        lines.append(f'#EXTINF:-1 tvg-id="{attr(c["id"])}" tvg-name="{name}" '
                     f'tvg-logo="{attr(c["logo"])}" group-title="{GROUP}",{name}')
        lines.append(c["url"])
    with open(M3U_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def write_epg(channels):
    tv = ET.Element("tv", {"generator-info-name": "fast_scraper"})
    for c in channels:
        node = ET.SubElement(tv, "channel", id=c["id"])
        ET.SubElement(node, "display-name").text = attr(c["name"])
        if c["logo"]:
            ET.SubElement(node, "icon", src=c["logo"])
    for c in channels:  # XMLTV requires all channels before programmes
        for p in c["programmes"]:
            node = ET.SubElement(tv, "programme", start=p["start"],
                                 stop=p["stop"], channel=c["id"])
            ET.SubElement(node, "title", lang="en").text = p["title"] or c["name"]
            if p["sub"]:
                ET.SubElement(node, "sub-title", lang="en").text = p["sub"]
            if p["desc"]:
                ET.SubElement(node, "desc", lang="en").text = p["desc"]
    xml = ET.tostring(tv, encoding="utf-8", xml_declaration=True)
    with open(EPG_FILE, "wb") as f:
        f.write(gzip.compress(xml, mtime=0))


def main():
    channels, fresh = [], 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for label, scrape, suffix in (("Tubi", scrape_tubi, TUBI_SUFFIX),
                                      ("Roku", scrape_roku, ROKU_SUFFIX)):
            try:
                found = scrape(browser)
                if not found:
                    raise RuntimeError("no channels returned")
                fresh += len(found)
                print(f"{label}: {len(found)} channels")
            except Exception as error:
                found = load_previous(suffix)
                print(f"::warning::{label} failed ({clean(error)}); "
                      f"kept {len(found)} previous channels")
            channels += found
        browser.close()

    if not fresh:
        sys.exit("Both sources failed. Existing files left untouched.")

    # Sort by tvg-name (case-insensitive); id breaks ties for stable output.
    channels.sort(key=lambda c: (attr(c["name"]).casefold(), c["id"]))
    write_m3u(channels)
    write_epg(channels)
    print(f"Wrote {len(channels)} channels")


if __name__ == "__main__":
    main()
