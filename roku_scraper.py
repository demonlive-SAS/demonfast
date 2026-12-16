#!/usr/bin/env python3
"""Roku Channel live TV -> roku.m3u8 + roku_epg.xml.gz (personal use)."""
import gzip
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from playwright.sync_api import sync_playwright

BASE = "https://app.roku.com"
CONTENT = "https://content.sr.roku.com/content/v1/roku-trc/{}?featureInclude=linearSchedule"
SUFFIX = " (Roku)"
DELAY = 0.3
LIMIT = int(os.getenv("ROKU_LIMIT", "0"))  # e.g. 10 for a test run


def walk(node):
    """Yield every dict in a JSON tree, so small schema changes don't break us."""
    if isinstance(node, dict):
        yield node
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            yield from walk(item)


def first(node, key):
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


def image(node):
    for d in walk(node):
        for key in ("path", "url"):
            v = d.get(key)
            if isinstance(v, str) and v.startswith("http") and ("image" in v or re.search(r"\.(png|jpe?g|webp)", v)):
                return v
    return ""


class Roku:
    def __init__(self, request):
        self.request = request
        self.csrf = None

    def get(self, path):
        r = self.request.get(BASE + path, timeout=30000)
        if not r.ok or "json" not in r.headers.get("content-type", ""):
            raise RuntimeError(f"GET {path[:80]} -> HTTP {r.status}, not JSON")
        return r.json()

    def refresh_csrf(self):
        self.csrf = self.get("/api/v1/csrf")["csrf"]

    def epg(self):
        for path in ("/api/v4/epg", "/api/v2/epg"):
            try:
                data = self.get(path)
                if find_stations(data):
                    return data
                with open("debug_epg.json", "w") as f:
                    json.dump(data, f)
                print(f"{path}: no stations recognised (saved debug_epg.json)")
            except Exception as e:
                print(e)
        sys.exit("Could not read the channel list")

    def details(self, sid):
        return self.get("/api/v2/homescreen/content/" + quote(CONTENT.format(sid), safe=""))

    def stream(self, sid, details):
        option = (first(details, "viewOptions") or [{}])[0]
        body = {"rokuId": sid, "mediaFormat": "m3u", "drmType": "widevine",
                "quality": "fhd", "providerId": option.get("providerId", "rokuavod")}
        if option.get("playId"):
            body["playId"] = option["playId"]
        r = self.request.post(BASE + "/api/v3/playback", data=body,
                              headers={"csrf-token": self.csrf}, timeout=30000)
        if not r.ok:
            raise RuntimeError(f"playback HTTP {r.status}")
        result = r.json()
        if result.get("drm"):
            return None  # DRM protected: skipped on purpose
        return result.get("url")


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def programmes(*sources):
    seen = {}
    for source in sources:
        for schedule in (d["linearSchedule"] for d in walk(source) if d.get("linearSchedule")):
            for item in schedule:
                if not item.get("date") or not item.get("duration"):
                    continue
                start = parse_time(item["date"])
                c = item.get("content") or {}
                seen[start] = {
                    "start": start,
                    "stop": start + timedelta(seconds=int(item["duration"])),
                    "title": c.get("title") or "No information",
                    "sub": c.get("episodeTitle") or "",
                    "desc": c.get("description") or "",
                }
    return [seen[k] for k in sorted(seen)]


def clean(text):
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(text))
    return " ".join(text.split())


def write_outputs(channels):
    channels.sort(key=lambda c: c["name"].casefold())

    repo = os.getenv("GITHUB_REPOSITORY")
    branch = os.getenv("GITHUB_REF_NAME", "main")
    epg_url = f"https://raw.githubusercontent.com/{repo}/{branch}/roku_epg.xml.gz" if repo else "roku_epg.xml.gz"

    with open("roku.m3u8", "w", encoding="utf-8") as f:
        f.write(f'#EXTM3U url-tvg="{epg_url}"\n')
        for c in channels:
            attr = c["name"].replace('"', "'")
            f.write(f'#EXTINF:-1 tvg-id="{c["id"]}" tvg-name="{attr}" '
                    f'tvg-logo="{c["logo"]}" group-title="Fast Roku/Tubi",{c["name"]}\n{c["url"]}\n')

    tv = ET.Element("tv", {"generator-info-name": "roku_scraper"})
    for c in channels:
        ch = ET.SubElement(tv, "channel", id=c["id"])
        ET.SubElement(ch, "display-name").text = c["name"]
        if c["logo"]:
            ET.SubElement(ch, "icon", src=c["logo"])
    for c in channels:
        for p in c["programmes"]:
            el = ET.SubElement(tv, "programme", channel=c["id"],
                               start=p["start"].strftime("%Y%m%d%H%M%S +0000"),
                               stop=p["stop"].strftime("%Y%m%d%H%M%S +0000"))
            ET.SubElement(el, "title").text = clean(p["title"])
            if p["sub"]:
                ET.SubElement(el, "sub-title").text = clean(p["sub"])
            if p["desc"]:
                ET.SubElement(el, "desc").text = clean(p["desc"])

    with gzip.open("roku_epg.xml.gz", "wb") as f:
        ET.ElementTree(tv).write(f, encoding="utf-8", xml_declaration=True)


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(locale="en-US", timezone_id="America/New_York")
        page = context.new_page()
        page.goto(BASE + "/", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)  # let cookies settle

        roku = Roku(context.request)
        roku.refresh_csrf()
        stations = list(find_stations(roku.epg()).items())
        if LIMIT:
            stations = stations[:LIMIT]
        print(f"Found {len(stations)} stations")

        channels, failed = [], 0
        for i, (sid, entry) in enumerate(stations, 1):
            title = clean(entry["station"]["title"])
            try:
                if i % 100 == 0:
                    roku.refresh_csrf()
                details = roku.details(sid)
                url = roku.stream(sid, details)
                if url:
                    channels.append({
                        "id": str(sid),
                        "name": title + SUFFIX,
                        "logo": image(entry["station"]),
                        "url": url,
                        "programmes": programmes(entry["node"], details),
                    })
            except Exception as e:
                failed += 1
                print(f"[{i}] {title}: {e}")
            time.sleep(DELAY)
        browser.close()

    if not channels or failed > len(stations) / 2:
        sys.exit(f"Too many failures ({failed}); keeping the previous files")
    write_outputs(channels)
    total = sum(len(c["programmes"]) for c in channels)
    print(f"Wrote {len(channels)} channels, {total} programmes, {failed} failed")


if __name__ == "__main__":
    main()
