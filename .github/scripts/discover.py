#!/usr/bin/env python3
"""Discover the latest PHP patch release for each maintained line (versions.json)
plus the New Relic PHP agent version, and emit a GitHub Actions build matrix.

New Relic: newest release at least 7 days old (supply-chain cooldown), its sha256 taken from New
Relic's release-data on GitHub and the tarball's GPG signature checked against the pinned key."""
import base64
import datetime as dt
import functools
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

IMAGE = os.environ.get("IMAGE", "docker.io/lucidmodules/docker-magento2-php-new-relic")


RETRY_STATUSES = {403, 429, 500, 502, 503, 504}
REGISTRY = "https://registry-1.docker.io"
REGISTRY_AUTH = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"


def fetch_json(url, headers=None, attempts=5):
    """GET a JSON document, retrying transient failures with exponential backoff.
    Returns (data, response headers)."""
    headers = {"User-Agent": "lucidmodules-ci", **(headers or {})}
    if "api.github.com" in url and (token := os.environ.get("GH_TOKEN")):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response), response.headers
        except urllib.error.URLError as exc:  # HTTPError is a subclass
            status = getattr(exc, "code", None)
            if attempt == attempts or (status is not None and status not in RETRY_STATUSES):
                raise
            delay = 2 ** attempt
            print(f"::warning::{url}: {exc}; retrying in {delay}s ({attempt}/{attempts - 1})", file=sys.stderr)
            time.sleep(delay)


def get_json(url):
    return fetch_json(url)[0]


def next_link(link_header, base_url):
    if link_header and (m := re.search(r'<([^>]+)>;\s*rel="next"', link_header)):
        return urllib.parse.urljoin(base_url, m.group(1))
    return None


@functools.lru_cache(maxsize=None)
def hub_tags(repo):
    """All tags of a Docker Hub repository, fetched through the registry API (the same
    endpoint `docker pull` uses). hub.docker.com's web API intermittently answers
    anonymous requests from GitHub-hosted runners with 403, the registry does not."""
    token = get_json(REGISTRY_AUTH.format(repo=repo))["token"]
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{REGISTRY}/v2/{repo}/tags/list"
    tags = []
    while url:
        data, response_headers = fetch_json(url, headers)
        tags += data.get("tags") or []
        url = next_link(response_headers.get("Link"), url)
    return tuple(tags)


def latest_php(line):
    pattern = re.compile(rf"{re.escape(line)}\.(\d+)-fpm")
    patches = [int(m.group(1)) for t in hub_tags("library/php") if (m := pattern.fullmatch(t))]
    return f"{line}.{max(patches)}" if patches else None


# Supply chain: only use New Relic agent releases at least this old (PHP itself is not delayed).
MIN_RELEASE_AGE_DAYS = 7
NR_TARBALL_KEY = pathlib.Path(".github/keys/newrelic-tarball-4CF4D051.asc")
NR_TARBALL_KEY_FPR = "7F952A2DFAC77DB3AE9F8449B0B877AD4CF4D051"
NR_HASHES_URL = "https://api.github.com/repos/newrelic/newrelic-php-agent/contents/release-data/tarball-hashes.json"
NR_DOWNLOAD = "https://download.newrelic.com/php_agent/archive/{v}/newrelic-php5-{v}-linux.tar.gz"


def version_key(version):
    return tuple(map(int, version.split(".")))


def dockerfile_default(arg):
    """Default value of an ARG in the Dockerfile: the reviewed floor we never go below."""
    m = re.search(rf"^ARG {arg}=(\S+)$", open("Dockerfile").read(), re.M)
    if not m:
        sys.exit(f"Dockerfile has no default for ARG {arg}")
    return m.group(1)


def download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": "lucidmodules-ci"})
    with urllib.request.urlopen(req, timeout=120) as response, open(path, "wb") as fh:
        shutil.copyfileobj(response, fh)


def published_sha256(version):
    """sha256 of the glibc tarball from New Relic's release-data on GitHub (independent of the download host)."""
    data = json.loads(base64.b64decode(get_json(NR_HASHES_URL)["content"]))
    filename = f"newrelic-php5-{version}-linux.tar.gz"
    for release in data["releases"]:
        if release["version"] == version:
            for f in release["files"]:
                if f["filename"] == filename:
                    return f["sha256"]
    sys.exit(f"New Relic publishes no sha256 for {filename}; refusing to build it")


def verify_tarball(version, sha256):
    """Download the tarball and its signature; check the published sha256 and the GPG signature
    against the pinned tarball key. Exits on any mismatch."""
    url = NR_DOWNLOAD.format(v=version)
    with tempfile.TemporaryDirectory() as tmp:
        tarball, signature, home = f"{tmp}/agent.tar.gz", f"{tmp}/agent.tar.gz.asc", f"{tmp}/gnupg"
        download(url, tarball)
        download(url + ".asc", signature)
        actual = hashlib.sha256(open(tarball, "rb").read()).hexdigest()
        if actual != sha256:
            sys.exit(f"{url}: sha256 {actual} does not match published {sha256}")
        os.mkdir(home, 0o700)
        gpg = ["gpg", "--batch", "--homedir", home]
        subprocess.run(gpg + ["--import", str(NR_TARBALL_KEY)], check=True, capture_output=True)
        result = subprocess.run(gpg + ["--status-fd", "1", "--verify", signature, tarball],
                                capture_output=True, text=True)
        if f"[GNUPG:] VALIDSIG {NR_TARBALL_KEY_FPR} " not in result.stdout:
            sys.exit(f"{url}: no valid signature from {NR_TARBALL_KEY_FPR}\n{result.stdout}{result.stderr}")


def latest_new_relic():
    """Newest New Relic agent release that is at least MIN_RELEASE_AGE_DAYS old (or exactly the
    Dockerfile default, the reviewed floor, which we never go below). Returns (version, sha256)."""
    floor = dockerfile_default("NEW_RELIC_VERSION")
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=MIN_RELEASE_AGE_DAYS)
    candidates = []
    for release in get_json("https://api.github.com/repos/newrelic/newrelic-php-agent/releases?per_page=30"):
        version = release["tag_name"].lstrip("v")
        published = dt.datetime.fromisoformat(release["published_at"].replace("Z", "+00:00"))
        if release["draft"] or release["prerelease"] or not re.fullmatch(r"\d+(\.\d+){3}", version):
            continue
        if (published <= cutoff or version == floor) and version_key(version) >= version_key(floor):
            candidates.append(version)
    if not candidates:
        sys.exit(f"no New Relic release >= {floor} that is {MIN_RELEASE_AGE_DAYS}+ days old")
    version = max(candidates, key=version_key)
    sha256 = published_sha256(version)
    verify_tarball(version, sha256)
    return version, sha256


def main():
    lines = json.load(open("versions.json"))["php_lines"]
    lines.sort(key=lambda l: tuple(map(int, l.split("."))))
    new_relic, new_relic_sha256 = latest_new_relic()

    available = []
    for line in lines:
        php_version = latest_php(line)
        if not php_version:
            print(f"::warning::no php {line}.*-fpm tag found on Docker Hub, skipping {line}", file=sys.stderr)
            continue
        available.append((line, php_version))

    if not available:
        sys.exit("no buildable PHP lines discovered")

    newest = available[-1][0]
    entries = []
    for line, php_version in available:
        tags = [f"{php_version}-{new_relic}", line]
        if line == newest:
            tags.append("latest")
        entries.append({
            "php_version": php_version,
            "new_relic_version": new_relic,
            "new_relic_sha256": new_relic_sha256,
            "tags": ",".join(f"{IMAGE}:{t}" for t in tags),
        })

    matrix = json.dumps({"include": entries})
    print(matrix)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a") as fh:
            fh.write(f"matrix={matrix}\n")


if __name__ == "__main__":
    main()
