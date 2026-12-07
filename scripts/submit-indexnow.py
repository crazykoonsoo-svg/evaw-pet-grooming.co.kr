#!/usr/bin/env python3
"""Submit changed public pages to Naver after the production deployment succeeds."""

from html.parser import HTMLParser
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

ORIGIN = "https://evaw-pet-grooming.co.kr"
ENDPOINT = "https://searchadvisor.naver.com/indexnow"
NAMESPACE = {"map": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def command(*args):
    return subprocess.check_output(args).decode("utf-8")


def sitemap_entries(commit):
    xml = ET.fromstring(command("git", "show", f"{commit}:sitemap.xml"))
    result = {}
    for entry in xml.findall("map:url", NAMESPACE):
        loc = entry.findtext("map:loc", namespaces=NAMESPACE)
        url = urlsplit(loc)
        if (f"{url.scheme}://{url.netloc}" != ORIGIN or url.query or url.fragment
                or not url.path.endswith("/")):
            raise ValueError(f"Unexpected sitemap address: {loc}")
        path = quote(unquote(url.path), safe="/-._~")
        if path in result:
            raise ValueError(f"Duplicate sitemap address: {loc}")
        result[path] = entry.findtext("map:lastmod", namespaces=NAMESPACE)
    return result


class PageMetadata(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.canonicals = []
        self.noindex = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and attrs.get("rel", "").lower() == "canonical":
            self.canonicals.append(unquote(attrs.get("href", "")))
        if tag == "meta" and attrs.get("name", "").lower() in {"robots", "yeti"}:
            tokens = attrs.get("content", "").lower().replace(",", " ").split()
            self.noindex |= bool({"noindex", "none"}.intersection(tokens))


def canonical_url(commit, filename):
    try:
        html = subprocess.check_output(
            ["git", "show", f"{commit}:{filename}"], stderr=subprocess.DEVNULL,
        ).decode("utf-8-sig")
    except subprocess.CalledProcessError:
        return None
    metadata = PageMetadata(html)
    path = "/" + filename.removesuffix("index.html")
    if metadata.noindex or metadata.canonicals != [ORIGIN + path]:
        return None
    return ORIGIN + quote(path, safe="/-._~")


def changed_urls(base):
    before, after = sitemap_entries(base), sitemap_entries("HEAD")
    paths = before.keys() ^ after.keys()
    paths.update(path for path in before.keys() & after.keys() if before[path] != after[path])
    files = command("git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD").split("\0")
    for filename in files:
        if filename == "index.html" or filename.endswith("/index.html"):
            for commit in ("HEAD", base):
                url = canonical_url(commit, filename)
                if url:
                    paths.add(urlsplit(url).path)
    return [ORIGIN + path for path in sorted(paths)]


def comparison_base(repo):
    current_run = int(os.environ["GITHUB_RUN_ID"])
    runs = json.loads(command(
        "gh", "api", "--method", "GET", f"repos/{repo}/actions/workflows/indexnow.yml/runs",
        "-f", "branch=main", "-f", "status=success", "-F", "per_page=30",
    ))["workflow_runs"]
    for run in runs:
        if run["id"] >= current_run:
            continue
        sha = run["head_sha"]
        if subprocess.run(["git", "merge-base", "--is-ancestor", sha, "HEAD"]).returncode == 0:
            return sha
    return os.environ["INDEXNOW_INITIAL_BASE"]


def wait_for_vercel(repo, sha):
    for attempt in range(36):
        status = json.loads(command("gh", "api", f"repos/{repo}/commits/{sha}/status"))
        vercel = next((item for item in status["statuses"] if item["context"] == "Vercel"), None)
        if vercel:
            if vercel["state"] == "success":
                print(f"Vercel production deployment succeeded for {sha[:12]}.", flush=True)
                return
            if vercel["state"] in {"failure", "error"}:
                raise RuntimeError(f"Vercel deployment failed: {vercel.get('target_url', '')}")
        if attempt < 35:
            time.sleep(10)
    raise RuntimeError("Vercel did not report a successful production deployment.")


def verify_public_key(location, key):
    for attempt in range(6):
        try:
            request = Request(location, headers={"Cache-Control": "no-cache"})
            with urlopen(request, timeout=12) as response:
                if response.geturl() == location and response.read(256).strip() == key.encode("ascii"):
                    print("Public IndexNow key verified (HTTP 200).", flush=True)
                    return
        except (URLError, TimeoutError):
            pass
        if attempt < 5:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("Could not verify the deployed IndexNow key.")


def notify(key, location, urls):
    payload = {"host": urlsplit(ORIGIN).hostname, "key": key, "keyLocation": location, "urlList": urls}
    request = Request(ENDPOINT, data=json.dumps(payload).encode("utf-8"),
                      headers={"Content-Type": "application/json; charset=utf-8"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=18) as response:
                if response.status not in (200, 202):
                    raise RuntimeError(f"Unexpected IndexNow response: HTTP {response.status}")
                print(f"Naver IndexNow HTTP {response.status} for {len(urls)} URL(s):", flush=True)
                print("\n".join(urls), flush=True)
                return
        except HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise RuntimeError(f"Naver IndexNow returned HTTP {error.code}.") from error
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(10 * (attempt + 1))


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--list":
        print("\n".join(changed_urls(sys.argv[2])))
        return
    repo = os.environ["GITHUB_REPOSITORY"]
    base = comparison_base(repo)
    urls = changed_urls(base)
    print(f"Found {len(urls)} changed URL(s) since {base[:12]}.", flush=True)
    if not urls:
        return
    wait_for_vercel(repo, os.environ["GITHUB_SHA"])
    key = os.environ["INDEXNOW_KEY"]
    key_file = f"{key}.txt"
    if Path(key_file).read_text(encoding="utf-8").strip() != key:
        raise ValueError("IndexNow key does not match its file.")
    location = f"{ORIGIN}/{key_file}"
    verify_public_key(location, key)
    for offset in range(0, len(urls), 1000):
        notify(key, location, urls[offset:offset + 1000])


if __name__ == "__main__":
    main()
