import hashlib
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from update_maps_json import (
    bump_minor,
    rebuild_manifest,
    release_digests,
    release_location,
    update_release_only,
)

REPO = "R-P-S/SC2Campaigns"
URL = f"https://github.com/{REPO}/releases/download/test/Shared.SC2Mod"
OLD = "a" * 64
NEW = "b" * 64


def release_entry(url=URL, digest=OLD):
    return {"name": "Shared.SC2Mod", "version": "1.99", "sha256": digest,
            "url": url, "release_asset": True}


def campaign(title, entries):
    return {"title": title, "version": "2.99", "asset": f"{title}.png",
            "maps": entries, "folder": title.lower()}


def fixture_api(digest="sha256:" + NEW, state="uploaded"):
    calls = []

    def get_json(path):
        calls.append(path)
        if "/tags/" in path:
            return {"id": 123, "draft": False}
        return [{"name": "Shared.SC2Mod", "state": state, "digest": digest}]

    return get_json, calls


class ManifestTests(unittest.TestCase):
    def test_release_refs_are_deduplicated_and_all_updated(self):
        original = [campaign("One", [release_entry()]), campaign("Two", [release_entry()])]
        get_json, calls = fixture_api()
        digests = release_digests(original, REPO, get_json)
        self.assertEqual(digests, {URL: NEW})
        self.assertEqual(len(calls), 2)
        counts = Counter()
        result = update_release_only(original, digests, counts)
        self.assertEqual([c["version"] for c in result], ["3.0", "3.0"])
        for c in result:
            self.assertEqual(c["maps"][0]["sha256"], NEW)
            self.assertEqual(c["maps"][0]["version"], "2.0")
        self.assertEqual(counts, {"release": 2, "campaign": 2})
        self.assertEqual(original[0]["maps"][0]["sha256"], OLD)
        self.assertEqual(update_release_only(result, digests, Counter()), result)

    def test_unchanged_checks_and_missing_digest(self):
        original = [campaign("One", [release_entry()])]
        get_json, _ = fixture_api("sha256:" + OLD)
        self.assertEqual(update_release_only(original, release_digests(original, REPO, get_json), Counter()), original)
        for digest, state in [(None, "uploaded"), ("sha256:123", "uploaded"), ("sha256:" + NEW, "new")]:
            get_json, _ = fixture_api(digest, state)
            with self.assertRaises(ValueError):
                release_digests(original, REPO, get_json)

    def test_release_location_and_exact_tag(self):
        self.assertEqual(
            release_location(f"https://github.com/{REPO}/releases/download/patch%2Fone/My%20Mod.SC2Mod", REPO),
            ("patch/one", "My Mod.SC2Mod"),
        )
        with self.assertRaises(ValueError):
            release_location("https://example.com/Shared.SC2Mod", REPO)
        with self.assertRaises(ValueError):
            release_location("https://github.com/other/repo/releases/download/test/Shared.SC2Mod", REPO)

    def test_paginated_assets(self):
        calls = []
        def api(path):
            calls.append(path)
            if "/tags/" in path:
                return {"id": 123}
            if path.endswith("page=1"):
                return [{"name": f"other_{i}"} for i in range(100)]
            return [{"name": "Shared.SC2Mod", "state": "uploaded", "digest": "sha256:" + NEW}]
        self.assertEqual(release_digests([campaign("One", [release_entry()])], REPO, api), {URL: NEW})
        self.assertEqual(len(calls), 3)

    def test_both_mode_bumps_campaign_once_and_preserves_release_url(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "campaigns" / "One"
            (folder / "mods").mkdir(parents=True)
            (folder / "mods" / "Shared.SC2Mod").write_bytes(b"stale local copy")
            (folder / "Mission.SC2Map").write_bytes(b"new content")
            repo_entry = {"name": "Mission.SC2Map", "version": "1.0", "sha256": OLD,
                          "url": "https://example.com/old"}
            original = [campaign("One", [repo_entry, release_entry()])]
            counts = Counter()
            result = rebuild_manifest(original, REPO, {URL: NEW}, counts, root)
            self.assertEqual(result[0]["version"], "3.0")
            entries = {entry["name"]: entry for entry in result[0]["maps"]}
            self.assertEqual(entries["Shared.SC2Mod"]["sha256"], NEW)
            self.assertEqual(entries["Shared.SC2Mod"]["url"], URL)
            self.assertEqual(entries["Mission.SC2Map"]["sha256"], hashlib.sha256(b"new content").hexdigest())
            self.assertEqual(counts, {"repository": 1, "release": 1, "campaign": 1})
            self.assertEqual(rebuild_manifest(result, REPO, {URL: NEW}, Counter(), root), result)
            repo_only = rebuild_manifest(original, REPO, None, Counter(), root)
            self.assertEqual(repo_only[0]["maps"][1], release_entry())
            release_only = update_release_only(original, {URL: NEW}, Counter())
            self.assertEqual(release_only[0]["maps"][0], repo_entry)

    def test_version_rollover(self):
        self.assertEqual(bump_minor("1.99"), "2.0")
        self.assertEqual(bump_minor("2.0"), "2.1")


if __name__ == "__main__":
    unittest.main()
