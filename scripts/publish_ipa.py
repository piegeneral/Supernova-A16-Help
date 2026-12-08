#!/usr/bin/env python3
"""Validate an approved IPA submission, publish it as a GitHub Release asset,
and update the static community catalog. Never executes code from the IPA."""
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import plistlib
from pathlib import Path

REPO = os.environ["GH_REPO"]
ISSUE = int(os.environ["ISSUE_NUMBER"])
MAX_BYTES = 500 * 1024 * 1024
ALLOWED_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}

def fail(message):
    raise SystemExit("IPA publish failed: " + message)

def field(body, heading):
    pattern = r"^### " + re.escape(heading) + r"\s*\n+(.*?)(?=\n### |\Z)"
    match = re.search(pattern, body, re.M | re.S)
    if not match:
        fail("Missing form field: " + heading)
    value = match.group(1).strip()
    if not value or value.lower() in {"_no response_", "n/a"}:
        fail("Empty form field: " + heading)
    return value

def check_host(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        fail("Only public HTTPS download links are accepted.")
    host = parsed.hostname.lower()
    if host not in ALLOWED_HOSTS and not host.endswith(".githubusercontent.com"):
        fail("For safety, v1 accepts direct GitHub/GitHub-hosted IPA links only.")
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not addresses:
            fail("Could not resolve the download host.")
        for item in addresses:
            ip = ipaddress.ip_address(item[4][0])
            if not ip.is_global:
                fail("The download host resolved to a non-public address.")
    except OSError:
        fail("Could not safely resolve the download host.")
    return parsed

class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def download(url, destination):
    check_host(url)
    opener = urllib.request.build_opener(SafeRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": "Supernova-A16-IPA-Review/1.0"})
    try:
        with opener.open(request, timeout=45) as response, open(destination, "wb") as out:
            final_url = response.geturl()
            check_host(final_url)
            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_BYTES:
                fail("IPA exceeds the 500 MiB upload limit.")
            total = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    fail("IPA exceeds the 500 MiB upload limit.")
                out.write(chunk)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        fail("Could not download the IPA: " + str(exc))
    if total == 0:
        fail("Downloaded file is empty.")
    return total

def main():
    issue = json.loads(subprocess.check_output(
        ["gh", "api", f"repos/{REPO}/issues/{ISSUE}"], text=True
    ))
    if issue.get("pull_request"):
        fail("Pull requests cannot be published as IPA submissions.")
    if not (issue.get("title") or "").startswith("[IPA submission]:"):
        fail("This issue is not an IPA submission.")
    if issue.get("state") != "open":
        fail("Only open submissions can be published.")
    body = issue.get("body") or ""
    app_name = field(body, "App name")
    version = field(body, "App version")
    download_url = field(body, "IPA download link")
    source_url = field(body, "Developer or original source")
    compatibility = field(body, "iOS compatibility")
    details = field(body, "App details")
    rights = field(body, "Distribution permission")
    if "I am the developer" not in rights or "I understand this submission is public" not in rights:
        fail("Required distribution and public-submission confirmations were not found.")
    if not source_url.startswith("https://"):
        fail("The developer/original source must be an HTTPS URL.")

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", app_name).strip("-._")[:60] or "Community-App"
    safe_version = re.sub(r"[^A-Za-z0-9._-]+", "-", version).strip("-._")[:32] or "version"
    tag = f"community-ipa-{ISSUE}"
    filename = f"{safe_name}-{safe_version}.ipa"

    with tempfile.TemporaryDirectory() as temp:
        ipa_path = Path(temp) / filename
        size = download(download_url, ipa_path)
        hasher = hashlib.sha256()
        with open(ipa_path, "rb") as source_file:
            for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                hasher.update(chunk)
        digest = hasher.hexdigest()
        try:
            with zipfile.ZipFile(ipa_path) as archive:
                entries = archive.infolist()
                if len(entries) > 50000 or sum(entry.file_size for entry in entries) > 1024 * 1024 * 1024:
                    fail("IPA archive exceeds the safe inspection limits.")
                bad = archive.testzip()
                if bad:
                    fail("IPA archive integrity check failed.")
                plist_names = [n for n in archive.namelist()
                               if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)]
                if not plist_names:
                    fail("Archive does not contain Payload/*.app/Info.plist.")
                if len(plist_names) != 1:
                    fail("Expected one main app bundle in the IPA.")
                plist_info = archive.getinfo(plist_names[0])
                if plist_info.file_size > 5 * 1024 * 1024:
                    fail("App Info.plist is unexpectedly large.")
                info = plistlib.loads(archive.read(plist_names[0]))
        except (zipfile.BadZipFile, KeyError, plistlib.InvalidFileException) as exc:
            fail("File is not a valid readable iOS IPA: " + str(exc))

        bundle_id = str(info.get("CFBundleIdentifier", ""))
        if not bundle_id or len(bundle_id) > 255:
            fail("App bundle identifier is missing or invalid.")
        actual_version = str(info.get("CFBundleShortVersionString") or version)
        min_ios = str(info.get("MinimumOSVersion") or "Not specified")

        release_exists = subprocess.run(
            ["gh", "release", "view", tag, "--repo", REPO],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode == 0
        if release_exists:
            subprocess.run(
                ["gh", "release", "upload", tag, str(ipa_path), "--repo", REPO, "--clobber"],
                check=True
            )
        else:
            subprocess.run([
                "gh", "release", "create", tag, str(ipa_path), "--repo", REPO,
                "--title", f"{app_name} {actual_version}",
                "--notes", f"Community submission #{ISSUE}.\\n\\nSource: {source_url}\\nBundle ID: {bundle_id}\\nSHA-256: {digest}\\n\\nPublished after maintainer review."
            ], check=True)

    download_asset = f"https://github.com/{REPO}/releases/download/{tag}/{urllib.parse.quote(filename)}"
    catalog_path = Path("community/ipa-catalog.json")
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog = json.loads(catalog_path.read_text() if catalog_path.exists() else "[]")
    catalog = [item for item in catalog if item.get("issue_number") != ISSUE]
    catalog.append({
        "app_name": app_name,
        "version": actual_version,
        "bundle_id": bundle_id,
        "minimum_ios": min_ios,
        "compatibility": compatibility,
        "details": details,
        "source_url": source_url,
        "download_url": download_asset,
        "release_url": f"https://github.com/{REPO}/releases/tag/{tag}",
        "file_name": filename,
        "file_size": size,
        "sha256": digest,
        "issue_number": ISSUE
    })
    catalog.sort(key=lambda item: item["app_name"].lower())
    catalog_path.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n")

    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=True)
    subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=True)
    subprocess.run(["git", "add", str(catalog_path)], check=True)
    subprocess.run(["git", "commit", "-m", f"Publish community IPA submission #{ISSUE}"], check=True)
    subprocess.run(["git", "push"], check=True)
    print(f"Published {app_name} {actual_version} ({bundle_id}), {size} bytes, SHA-256 {digest}")

if __name__ == "__main__":
    main()
