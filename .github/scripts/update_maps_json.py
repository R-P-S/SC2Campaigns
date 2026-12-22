# .github/scripts/update_maps_json.py
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
MAPS_DIR = ROOT / "campaigns"
MAPS_JSON = ROOT / "maps.json"
VER_RE = re.compile(r"^(?P<maj>\d+)\.(?P<min>\d+)$")
SHA_RE = re.compile(r"sha256:([0-9a-fA-F]{64})")


def owner_repo() -> str:
    if (env := os.getenv("GITHUB_REPOSITORY")) and "/" in env:
        return env
    url = subprocess.check_output(
        ["git", "config", "--get", "remote.origin.url"], text=True
    ).strip()
    match = re.search(r"[/:]([^/]+)/([^/]+?)(?:\.git)?$", url)
    if not match:
        raise ValueError("Unable to determine <owner>/<repo>")
    return f"{match.group(1)}/{match.group(2)}"


def bump_minor(ver: str | None) -> str:
    match = VER_RE.match(ver or "") or VER_RE.match("1.0")
    major, minor = map(int, match.groups())
    carry, minor = divmod(minor + 1, 100)
    return f"{major + carry}.{minor}"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def slug(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", value).lower()


def release_location(url: str, repository: str) -> tuple[str, str]:
    """Return the exact tag and asset filename (not merely the filename)."""
    parsed = urlsplit(url)
    parts = parsed.path.split("/")
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != "github.com"
        or len(parts) < 7
        or "/".join(parts[1:3]).lower() != repository.lower()
        or parts[3:5] != ["releases", "download"]
        or not all(parts[5:])
    ):
        raise ValueError(f"Unsupported release asset URL: {url}")
    return unquote("/".join(parts[5:-1])), unquote(parts[-1])


def github_json(path: str):
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "SC2Campaigns-manifest-updater",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request("https://api.github.com" + path, headers=headers), timeout=60) as response:
        return json.load(response)


def release_digests(manifest: list[dict], repository: str, get_json=github_json) -> dict[str, str]:
    """Read GitHub-computed SHA-256 digests once per release; never download assets."""
    locations = {}
    for block in manifest:
        for entry in block["maps"]:
            if entry.get("release_asset"):
                url = entry["url"]
                locations[url] = release_location(url, repository)

    by_tag = {}
    for tag, _ in sorted(set(locations.values())):
        if tag in by_tag:
            continue
        release = get_json(f"/repos/{repository}/releases/tags/{quote(tag, safe='')}")
        if release.get("draft"):
            raise ValueError(f"Release {tag!r} is a draft")
        assets = {}
        page = 1
        while True:
            batch = get_json(
                f"/repos/{repository}/releases/{release['id']}/assets?per_page=100&page={page}"
            )
            assets.update((asset["name"], asset) for asset in batch)
            if len(batch) < 100:
                break
            page += 1
        by_tag[tag] = assets

    digests = {}
    for url, (tag, name) in locations.items():
        asset = by_tag[tag].get(name)
        if not asset or asset.get("state") != "uploaded":
            raise ValueError(f"Release asset not found or not uploaded: {url}")
        match = SHA_RE.fullmatch(asset.get("digest") or "")
        if not match:
            raise ValueError(f"GitHub has no valid SHA-256 digest for {url}; refusing to publish a stale hash")
        digests[url] = match.group(1).lower()

    references = sum(
        bool(entry.get("release_asset"))
        for block in manifest for entry in block["maps"]
    )
    print(f"Checked {len(digests)} unique release assets ({references} manifest references)")
    return digests


def update_entry(old: dict, digest: str, counts: Counter, kind: str) -> dict:
    entry = old.copy()
    if entry.get("sha256") != digest:
        entry["sha256"] = digest
        entry["version"] = bump_minor(entry.get("version"))
        counts[kind] += 1
        print(f"Updated {kind}: {entry['name']} ({old.get('version', '1.0')} -> {entry['version']})")
    return entry


def update_release_only(manifest: list[dict], digests: dict[str, str], counts: Counter) -> list[dict]:
    """Touch only release entries and the affected campaign versions."""
    result = []
    for block in manifest:
        entries = [
            update_entry(entry, digests[entry["url"]], counts, "release")
            if entry.get("release_asset") else entry.copy()
            for entry in block["maps"]
        ]
        updated = {**block, "maps": entries}
        if entries != block["maps"]:
            updated["version"] = bump_minor(block.get("version"))
            counts["campaign"] += 1
        result.append(updated)
    return result


def rebuild_manifest(
    current_blocks: list[dict],
    repository: str,
    digests: dict[str, str] | None,
    counts: Counter,
    root: Path = ROOT,
) -> list[dict]:
    raw_base = f"https://raw.githubusercontent.com/{repository}/main/"
    current_by_folder = {}
    for block in current_blocks:
        key = block.get("folder", block["title"])
        for alias in (key, slug(key), slug(block["title"])):
            current_by_folder[alias] = block

    new_manifest = []
    for camp_dir in sorted((root / "campaigns").iterdir()):
        if not camp_dir.is_dir():
            continue

        folder = camp_dir.name
        old_block = current_by_folder.get(folder) or current_by_folder.get(slug(folder), {})
        pretty_title = old_block.get("title") or folder
        old_maps = {entry["name"]: entry for entry in old_block.get("maps", [])}
        camp_ver = old_block.get("version", "1.0")
        keep_release = {name: entry for name, entry in old_maps.items() if entry.get("release_asset")}

        files = list(camp_dir.glob("*.SC2Map"))
        files += list((camp_dir / "mods").glob("*.SC2Mod"))
        entries = []
        for path in sorted(files, key=lambda p: p.name.lower()):
            # A release-marked entry always describes its release URL, not a local copy.
            if path.name in keep_release:
                continue
            old = old_maps.get(path.name) or {"name": path.name, "version": "1.0", "sha256": ""}
            entry = update_entry(old, sha256(path), counts, "repository")
            entry["url"] = raw_base + quote(path.relative_to(root).as_posix())
            entries.append(entry)

        # Preserve release references, refreshing all of them in "both" mode.
        for old in keep_release.values():
            if digests is None:
                entries.append(old.copy())
            else:
                entries.append(update_entry(old, digests[old["url"]], counts, "release"))

        entries.sort(key=lambda m: (0 if "launcher" in m["name"].lower() else 1, m["name"].lower()))
        old_map_versions = {name: (m.get("sha256"), m.get("version")) for name, m in old_maps.items()}
        new_map_versions = {m["name"]: (m.get("sha256"), m.get("version")) for m in entries}
        if new_map_versions != old_map_versions:
            camp_ver = bump_minor(camp_ver)
            counts["campaign"] += 1

        block = {
            "title": pretty_title,
            "version": camp_ver,
            "asset": f"{pretty_title}.png",
            "maps": entries,
        }
        auto_folder = slug(pretty_title)
        if auto_folder != pretty_title:
            block["folder"] = auto_folder
        elif folder != pretty_title:
            block["folder"] = folder
        new_manifest.append(block)
    return new_manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh SC2Campaigns maps.json")
    parser.add_argument("--mode", choices=("both", "repository", "releases"), default="both")
    args = parser.parse_args()
    repository = owner_repo()
    current = json.loads(MAPS_JSON.read_text(encoding="utf-8")) if MAPS_JSON.exists() else []
    if not isinstance(current, list) or (args.mode == "releases" and not MAPS_JSON.exists()):
        raise ValueError("maps.json must contain an existing campaign list for release-only updates")

    counts = Counter()
    digests = release_digests(current, repository) if args.mode != "repository" else None
    if args.mode == "releases":
        updated = update_release_only(current, digests, counts)
    else:
        updated = rebuild_manifest(current, repository, digests, counts)

    # Keep existing bytes (including trailing newline) if nothing actually changed.
    if updated != current:
        MAPS_JSON.write_text(json.dumps(updated, indent=2), encoding="utf-8")
    print(f"maps.json complete: {counts['repository']} repository hashes updated, "
          f"{counts['release']} release references updated, {counts['campaign']} campaigns bumped")
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as file:
            file.write(
                "## Manifest scan\n\n"
                f"| Item | Count |\n| --- | ---: |\n"
                f"| Unique release assets checked | {len(digests) if digests is not None else 'Not selected'} |\n"
                f"| Repository hashes updated | {counts['repository']} |\n"
                f"| Release references updated | {counts['release']} |\n"
                f"| Campaign versions bumped | {counts['campaign']} |\n\n"
            )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Manifest update failed: {error}")

