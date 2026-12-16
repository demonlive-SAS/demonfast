#!/usr/bin/env python3
"""Scrape Tubi live channels into tubi.m3u8 and tubi.xml.gz."""
import gzip
import os
import re
import sys
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright

GROUP = "Fast Roku/Tubi"
SUFFIX = " (Tubi)"
M3U_FILE = "tubi.m3u8"
EPG_FILE = "tubi.xml.gz"
BATCH = 100
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
ENDPOINTS = [
    "https://tubitv.com/oz/epg/programming?content_id={ids}",
    "https://epg-cdn.production-public.tubi.io/content/epg/programming"
    "?platform=web&device_id={device}&lookahead=1&content_id={ids}",
]


def clean(text):
    """Strip control characters, quotes and newlines."""
    text = re.sub(r"[\x00-\x1f]+", " ", str(text or ""))
    return text.replace('"', "'").strip()


def first(value):
    if isinstance(value, list):
        return value[0] if value else ""
    return value or ""


def discover_ids(page):
    seen = set()

    def on_request(request):
        if "epg" in request.url:
            for group in re.findall(r"content_id=([\d,%C]+)", request.url):
                seen.update(re.findall(r"\d+", group.replace("%2C", ",")))

    page.on("request", on_request)
    page.goto("https://tubitv.com/live", wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(10000)

    ids = page.evaluate("""() => {
        const map = window.__data?.epg?.contentIdsByContainer || {};
        return Object.values(map).flat()
            .flatMap(c => c.contents || [c]).map(String);
    }""")
    ids = {i for i in ids if i.isdigit()} | seen

    if not ids:  # fallback: pull IDs out of the raw HTML
        html = page.content()
        for block in re.findall(r'"contents":\s*\[([^\]]*)\]', html):
            ids.update(re.findall(r"\d{5,}", block))
    return sorted(ids)


def fetch_rows(context, ids):
    device = str(uuid.uuid4())
    rows = {}
    for start in range(0, len(ids), BATCH):
        chunk = ",".join(ids[start:start + BATCH])
        for template in ENDPOINTS:
            url = template.format(ids=chunk, device=device)
            try:
                response = context.request.get(url, timeout=60000)
                if not response.ok:
                    print(f"HTTP {response.status}: {url[:80]}", file=sys.stderr)
                    continue
                data = response.json().get("rows", [])
            except Exception as error:
                print(f"Request failed: {error}", file=sys.stderr)
                continue
            if data:
                for row in data:
                    rows[str(row.get("content_id"))] = row
                break
    return rows


def parse_channels(rows):
    channels = []
    for cid, row in rows.items():
        resources = row.get("video_resources") or []
        stream = next((r["manifest"]["url"] for r in resources
                       if r.get("manifest", {}).get("url")), None)
        title = clean(row.get("title"))
        if not stream or not title:
            continue
        images = row.get("images") or {}
        channels.append({
            "id": f"tubi-{cid}",
            "name": title + SUFFIX,
            "logo": first(images.get("thumbnail") or images.get("poster")),
            "url": stream,
            "programs": row.get("programs") or [],
        })
    return sorted(channels, key=lambda c: c["name"].casefold())


def write_m3u(channels):
    repo = os.getenv("GITHUB_REPOSITORY")
    branch = os.getenv("GITHUB_REF_NAME", "main")
    epg = (f"https://raw.githubusercontent.com/{repo}/{branch}/{EPG_FILE}"
           if repo else EPG_FILE)
    lines = [f'#EXTM3U url-tvg="{epg}"']
    for c in channels:
        lines.append(
            f'#EXTINF:-1 tvg-id="{c["id"]}" tvg-name="{c["name"]}" '
            f'tvg-logo="{c["logo"]}" group-title="{GROUP}",{c["name"]}')
        lines.append(c["url"])
    with open(M3U_FILE, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def xmltv_time(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def write_epg(channels):
    tv = ET.Element("tv", {"generator-info-name": "tubi-scraper"})
    for c in channels:
        node = ET.SubElement(tv, "channel", id=c["id"])
        ET.SubElement(node, "display-name").text = c["name"]
        if c["logo"]:
            ET.SubElement(node, "icon", src=c["logo"])

    for c in channels:  # XMLTV requires all channels before programmes
        for p in c["programs"]:
            try:
                start, stop = xmltv_time(p["start_time"]), xmltv_time(p["end_time"])
            except (KeyError, ValueError, AttributeError):
                continue
            node = ET.SubElement(tv, "programme", start=start, stop=stop,
                                 channel=c["id"])
            ET.SubElement(node, "title", lang="en").text = clean(p.get("title")) or c["name"]
            if p.get("episode_title"):
                ET.SubElement(node, "sub-title", lang="en").text = clean(p["episode_title"])
            if p.get("description"):
                ET.SubElement(node, "desc", lang="en").text = clean(p["description"])

    xml = ET.tostring(tv, encoding="utf-8", xml_declaration=True)
    with open(EPG_FILE, "wb") as handle:
        handle.write(gzip.compress(xml, mtime=0))


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=UA, locale="en-US",
                                      timezone_id="America/Chicago")
        ids = discover_ids(context.new_page())
        print(f"Found {len(ids)} channel IDs")
        channels = parse_channels(fetch_rows(context, ids)) if ids else []
        browser.close()

    if not channels:
        sys.exit("No channels scraped (blocked, non-US IP, or site changed). "
                 "Existing files left untouched.")
    write_m3u(channels)
    write_epg(channels)
    print(f"Wrote {len(channels)} channels")


if __name__ == "__main__":
    main()
