"""
Tests for the maintainer commands of tools/bsp.py: packaging revisions,
pinned, fetch, compare, notes and upstream. Everything runs offline: fetch
reads a file:// folder and upstream gets its tag lists from a stub.

    python -m unittest discover -s tests
"""

import contextlib
import gzip
import hashlib
import io
import json
import os
import pathlib
import shutil
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import bsp  # noqa: E402
import bsp_patches  # noqa: E402

REPO = "RAKWireless/platform-rakwireless-rui3"
LONG_NAME = "cores/nRF5/" + "/".join(["deeply_nested_folder"] * 6) + "/a_source_file_with_a_long_name.c"


def make_tarball(path, members, compresslevel=6, fmt=tarfile.PAX_FORMAT):
    """Write a .tar.gz of members: [(name, bytes or None for a folder, mode)]."""
    with open(path, "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=compresslevel) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=fmt) as tar:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.mtime = 1700000000
            info.mode = mode
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))


SAMPLE_MEMBERS = [
    ("cores", None, 0o755),
    ("cores/nRF5", None, 0o755),
    ("cores/nRF5/main.c", b"int main(void) { return 0; }\n", 0o644),
    ("package.json", b'{"name": "framework-rui3-nrf52"}\n', 0o644),
    ("tools/run.sh", b"#!/bin/sh\necho hi\n", 0o755),
    (LONG_NAME, b"/* long */\n", 0o644),
]


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def platform_json(path, urls):
    packages = {name: {"type": "framework", "optional": True, "version": url} for name, url in urls.items()}
    packages["toolchain-gccarmnoneeabi"] = {"type": "toolchain", "version": "~1.90201.0"}
    with open(path, "w") as f:
        json.dump({"name": "rakwireless-rui3", "version": "4.3.0", "packages": packages}, f)


def pinned_urls(tag, revision=None, repo=REPO):
    return {info["package"]: bsp.asset_url(repo, family, tag, revision)
            for family, info in bsp.MCU_FAMILIES.items()}


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bsp-commands-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.dir, *parts)


class RevisionNamesTest(unittest.TestCase):
    def test_first_packaging_has_no_suffix(self):
        self.assertEqual(bsp.release_tag("v4.3.0_400"), "bsp-v4.3.0_400")
        self.assertEqual(bsp.asset_name("nrf52", "v4.3.0_400"), "framework-rui3-nrf52-v4.3.0_400.tar.gz")
        self.assertEqual(bsp.package_version("v4.3.0_400"), "4.3.0+400")
        self.assertEqual(
            bsp.asset_url(REPO, "stm32wle", "v4.3.0_400"),
            "https://github.com/%s/releases/download/bsp-v4.3.0_400/"
            "framework-rui3-stm32wle-v4.3.0_400.tar.gz" % REPO)

    def test_revision_suffix(self):
        self.assertEqual(bsp.release_tag("v4.3.0_400", 2), "bsp-v4.3.0_400-2")
        self.assertEqual(bsp.asset_name("apollo3", "v4.3.0_400", 2), "framework-rui3-apollo3-v4.3.0_400-2.tar.gz")
        self.assertEqual(bsp.package_version("v4.3.0_400", 2), "4.3.0+400.2")
        self.assertEqual(bsp.package_version("v4.3.0_400", 12), "4.3.0+400.12")
        self.assertEqual(
            bsp.asset_url(REPO, "nrf52", "v4.3.0_400", 3),
            "https://github.com/%s/releases/download/bsp-v4.3.0_400-3/"
            "framework-rui3-nrf52-v4.3.0_400-3.tar.gz" % REPO)

    def test_release_tag_round_trip(self):
        for tag, revision in (("v4.3.0_400", None), ("v4.3.0_400", 2), ("v5.0.2_350", 10)):
            self.assertEqual(bsp.parse_release_tag(bsp.release_tag(tag, revision)), (tag, revision))

    def test_malformed_release_tags(self):
        for name in ("bsp-v4.3.0_400-1", "bsp-v4.3.0_400-0", "bsp-v4.3.0_400-02", "bsp-v4.3.0_400-",
                     "bsp-v4.3.0_400-x", "v4.3.0_400", "bsp-v4.3_400", "bsp-4.3.0_400", "", None):
            with self.assertRaises(SystemExit, msg=name):
                bsp.parse_release_tag(name)

    def test_check_revision(self):
        self.assertIsNone(bsp.check_revision(None))
        self.assertIsNone(bsp.check_revision(""))
        self.assertEqual(bsp.check_revision("2"), 2)
        self.assertEqual(bsp.check_revision(7), 7)
        for bad in (0, 1, "1", "-2", "two", "2.0"):
            with self.assertRaises(SystemExit, msg=bad):
                bsp.check_revision(bad)

    def test_release_name_command(self):
        for argv, expected in ((["--tag", "v4.3.0_400"], "bsp-v4.3.0_400"),
                               (["--tag", "v4.3.0_400", "--revision", "2"], "bsp-v4.3.0_400-2"),
                               (["--tag", "v4.3.0_400", "--revision", ""], "bsp-v4.3.0_400")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                bsp.main(["release-name"] + argv)
            self.assertEqual(out.getvalue(), expected + "\n")
        for argv in (["--tag", "v4.3.0"], ["--tag", "v4.3.0_400", "--revision", "1"],
                     ["--tag", "v4.3.0_400; rm -rf /"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                bsp.main(["release-name"] + argv)

    def test_tag_format(self):
        for bad in ("4.3.0_400", "v4.3.0", "v4.3.0-400", "bsp-v4.3.0_400"):
            with self.assertRaises(SystemExit):
                bsp.parse_tag(bad)


class ManifestTest(TempDirTest):
    def read_manifest(self):
        with open(self.path("package.json")) as f:
            return json.load(f)

    def test_first_packaging_manifest(self):
        bsp.write_manifest(self.dir, "nrf52", "v4.3.0_400", "abc123")
        manifest = self.read_manifest()
        self.assertEqual(manifest["version"], "4.3.0+400")
        self.assertEqual(manifest["rui3"], {"upstream_tag": "v4.3.0_400", "upstream_commit": "abc123"})
        self.assertTrue(manifest["description"].endswith("tag v4.3.0_400."))

    def test_revision_manifest(self):
        bsp.write_manifest(self.dir, "nrf52", "v4.3.0_400", "abc123", revision=2)
        manifest = self.read_manifest()
        self.assertEqual(manifest["version"], "4.3.0+400.2")
        self.assertEqual(manifest["rui3"]["packaging_revision"], 2)
        self.assertTrue(manifest["description"].endswith("tag v4.3.0_400 (packaging revision 2)."))


class PinnedTest(TempDirTest):
    def test_first_packaging(self):
        platform_json(self.path("platform.json"), pinned_urls("v4.3.0_400"))
        self.assertEqual(bsp.pinned_release(self.path("platform.json")),
                         {"tag": "v4.3.0_400", "revision": None, "release": "bsp-v4.3.0_400", "repo": REPO})

    def test_revision_and_other_repo(self):
        platform_json(self.path("platform.json"), pinned_urls("v4.3.0_400", 2, repo="someone/fork"))
        self.assertEqual(bsp.pinned_release(self.path("platform.json")),
                         {"tag": "v4.3.0_400", "revision": 2, "release": "bsp-v4.3.0_400-2",
                          "repo": "someone/fork"})

    def test_packages_must_agree(self):
        urls = pinned_urls("v4.3.0_400")
        urls["framework-rui3-nrf52"] = bsp.asset_url(REPO, "nrf52", "v4.3.0_400", 2)
        platform_json(self.path("platform.json"), urls)
        with self.assertRaises(SystemExit) as cm:
            bsp.pinned_release(self.path("platform.json"))
        self.assertIn("different releases", str(cm.exception))

    def test_not_a_release_url(self):
        urls = pinned_urls("v4.3.0_400")
        urls["framework-rui3-apollo3"] = "file:///tmp/framework-rui3-apollo3-v4.3.0_400.tar.gz"
        platform_json(self.path("platform.json"), urls)
        with self.assertRaises(SystemExit) as cm:
            bsp.pinned_release(self.path("platform.json"))
        self.assertIn("not a release asset URL", str(cm.exception))

    def test_asset_name_must_match_release(self):
        urls = pinned_urls("v4.3.0_400")
        urls["framework-rui3-stm32wle"] = urls["framework-rui3-stm32wle"].replace(
            "stm32wle-v4.3.0_400.tar.gz", "stm32wle-v4.3.0_394.tar.gz")
        platform_json(self.path("platform.json"), urls)
        with self.assertRaises(SystemExit):
            bsp.pinned_release(self.path("platform.json"))

    def test_format(self):
        platform_json(self.path("platform.json"), pinned_urls("v4.3.0_400", 2))
        for fmt, expected in (("{tag}", "v4.3.0_400"), ("{revision}", "2"),
                              ("{release} {repo}", "bsp-v4.3.0_400-2 " + REPO)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                bsp.main(["pinned", "--platform-json", self.path("platform.json"), "--format", fmt])
            self.assertEqual(out.getvalue(), expected + "\n")

    def test_format_without_revision(self):
        platform_json(self.path("platform.json"), pinned_urls("v4.3.0_400"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bsp.main(["pinned", "--platform-json", self.path("platform.json"), "--format", "[{revision}]"])
        self.assertEqual(out.getvalue(), "[]\n")

    def test_repository_platform_json(self):
        # The repository's own platform.json must stay consistent.
        pin = bsp.pinned_release()
        self.assertEqual(pin["release"], bsp.release_tag(pin["tag"], pin["revision"]))


class FetchTest(TempDirTest):
    TAG = "v4.3.0_400"

    def publish(self, revision=None, corrupt=None):
        """A folder laid out like a GitHub release; returns its file:// URL."""
        src = self.path("release")
        os.makedirs(src, exist_ok=True)
        self.contents = {}
        for family in bsp.MCU_FAMILIES:
            name = bsp.asset_name(family, self.TAG, revision)
            data = ("%s payload" % family).encode()
            self.contents[name] = data
            with open(os.path.join(src, name), "wb") as f:
                f.write(data)
            digest = sha256(b"tampered" if family == corrupt else data)
            with open(os.path.join(src, name + ".sha256"), "w") as f:
                f.write("%s  %s\n" % (digest, name))
        with open(os.path.join(src, bsp.release_tag(self.TAG, revision) + ".json"), "w") as f:
            json.dump({"index": True}, f)
        return pathlib.Path(src).as_uri()

    def fetch(self, base, revision=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            paths = bsp.fetch_release(self.TAG, revision, self.path("out"), base_url=base)
        return paths, out.getvalue()

    def test_downloads_and_checks(self):
        paths, _ = self.fetch(self.publish())
        self.assertEqual([os.path.basename(p) for p in paths],
                         [bsp.asset_name(f, self.TAG) for f in bsp.MCU_FAMILIES])
        for path in paths:
            with open(path, "rb") as f:
                self.assertEqual(f.read(), self.contents[os.path.basename(path)])
            with open(path + ".sha256") as f:
                self.assertEqual(f.read().split()[0], sha256(self.contents[os.path.basename(path)]))
        self.assertTrue(os.path.isfile(self.path("out", "bsp-v4.3.0_400.json")))

    def test_revision_names(self):
        paths, _ = self.fetch(self.publish(revision=2), revision=2)
        self.assertEqual(os.path.basename(paths[0]), "framework-rui3-stm32wle-v4.3.0_400-2.tar.gz")
        self.assertTrue(os.path.isfile(self.path("out", "bsp-v4.3.0_400-2.json")))

    def test_keeps_matching_file_and_replaces_another(self):
        base = self.publish()
        self.fetch(base)
        stale = self.path("out", bsp.asset_name("nrf52", self.TAG))
        with open(stale, "wb") as f:
            f.write(b"something else")
        _, log = self.fetch(base)
        self.assertIn("framework-rui3-stm32wle-v4.3.0_400.tar.gz: already present", log)
        self.assertIn("framework-rui3-nrf52-v4.3.0_400.tar.gz: present with another sha256", log)
        with open(stale, "rb") as f:
            self.assertEqual(f.read(), b"nrf52 payload")

    def test_checksum_mismatch_fails(self):
        base = self.publish(corrupt="nrf52")
        with self.assertRaises(SystemExit) as cm:
            self.fetch(base)
        self.assertIn("does not match", str(cm.exception))
        self.assertFalse(os.path.exists(self.path("out", bsp.asset_name("nrf52", self.TAG))))

    def test_missing_release_fails_cleanly(self):
        base = self.publish()
        with self.assertRaises(SystemExit) as cm:
            with contextlib.redirect_stdout(io.StringIO()):
                bsp.fetch_release("v4.3.0_394", None, self.path("out"), base_url=base)
        self.assertIn("error:", str(cm.exception))

    def test_sha256_file_parsing(self):
        digest = "a" * 64
        self.assertEqual(bsp.parse_sha256_file("%s  x.tar.gz\n" % digest, "x.tar.gz"), digest)
        self.assertEqual(bsp.parse_sha256_file("%s *x.tar.gz\n" % digest.upper(), "x.tar.gz"), digest)
        with self.assertRaises(SystemExit):
            bsp.parse_sha256_file("%s  y.tar.gz\n" % digest, "x.tar.gz")
        with self.assertRaises(SystemExit):
            bsp.parse_sha256_file("not-a-digest  x.tar.gz\n", "x.tar.gz")


class CompareTest(TempDirTest):
    TAG = "v4.3.0_400"

    def write_set(self, folder, members=SAMPLE_MEMBERS, families=None, **kwargs):
        os.makedirs(self.path(folder), exist_ok=True)
        for family in families or bsp.MCU_FAMILIES:
            make_tarball(self.path(folder, bsp.asset_name(family, self.TAG)), members, **kwargs)

    def compare(self, families=None):
        return bsp.compare_dirs(self.path("a"), self.path("b"), self.TAG, families=families)

    def test_compression_level_and_tar_format_do_not_matter(self):
        self.write_set("a", compresslevel=1, fmt=tarfile.PAX_FORMAT)
        self.write_set("b", compresslevel=9, fmt=tarfile.GNU_FORMAT)
        a = self.path("a", bsp.asset_name("nrf52", self.TAG))
        b = self.path("b", bsp.asset_name("nrf52", self.TAG))
        # The archives really are different, down to the tar stream...
        self.assertNotEqual(bsp.sha256_of(a), bsp.sha256_of(b))
        self.assertNotEqual(bsp.tar_members(a)[1], bsp.tar_members(b)[1])
        # ...while every member is the same.
        identical, report = self.compare()
        self.assertTrue(identical, report)
        self.assertIn("Same contents in every package.", report)
        self.assertEqual(report.count("same contents |"), 3)

    def test_members(self):
        self.write_set("a")
        members, _ = bsp.tar_members(self.path("a", bsp.asset_name("nrf52", self.TAG)))
        self.assertEqual(members["cores"]["type"], "dir")
        self.assertEqual(members["tools/run.sh"]["mode"], "0755")
        self.assertEqual(members["cores/nRF5/main.c"]["sha256"], sha256(SAMPLE_MEMBERS[2][1]))
        self.assertIn(LONG_NAME, members)

    def test_changed_added_and_removed_members(self):
        self.write_set("a")
        changed = [m for m in SAMPLE_MEMBERS if m[0] not in ("package.json",)]
        changed = [(n, b"int main(void) { return 1; }\n" if n == "cores/nRF5/main.c" else d,
                    0o644 if n == "tools/run.sh" else mode) for n, d, mode in changed]
        changed.append(("variants/x/rui3_variant_app.h", b'#include "app.h"\n', 0o644))
        self.write_set("b", members=changed, families=["nrf52"])
        self.write_set("b", families=["stm32wle", "apollo3"])
        identical, report = self.compare()
        self.assertFalse(identical)
        self.assertIn("| `framework-rui3-nrf52` | 6 | 6 | 1 | 1 | 2 | **differs** |", report)
        self.assertIn("| `framework-rui3-stm32wle` | 6 | 6 | 0 | 0 | 0 | same contents |", report)
        self.assertIn("- `variants/x/rui3_variant_app.h`", report)
        self.assertIn("Only in a (1):\n- `package.json`", report)
        # Same size, other bytes: only the digest differs.
        self.assertIn("- `cores/nRF5/main.c`: sha256 %s -> %s" % (
            sha256(b"int main(void) { return 0; }\n")[:12], sha256(b"int main(void) { return 1; }\n")[:12]),
            report)
        self.assertIn("- `tools/run.sh`: mode 0755 -> 0644", report)

    def test_missing_tarball(self):
        self.write_set("a")
        self.write_set("b", families=["stm32wle", "nrf52"])
        identical, report = self.compare()
        self.assertFalse(identical)
        self.assertIn("missing in b", report)

    def test_command_exit_code(self):
        self.write_set("a")
        self.write_set("b")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            bsp.main(["compare", self.path("a"), self.path("b"), "--tag", self.TAG])
        self.assertEqual(cm.exception.code, 0)
        os.remove(self.path("b", bsp.asset_name("apollo3", self.TAG)))
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            bsp.main(["compare", self.path("a"), self.path("b"), "--tag", self.TAG])
        self.assertEqual(cm.exception.code, 1)


class NotesTest(unittest.TestCase):
    TAG = "v4.3.0_400"

    def index(self, revision=None):
        index = {}
        for family, info in bsp.MCU_FAMILIES.items():
            index[family] = {
                "package": info["package"],
                "version": bsp.package_version(self.TAG, revision),
                "upstream": info["upstream"],
                "upstream_tag": self.TAG,
                "upstream_commit": "0123456789abcdef0123",
                "file": bsp.asset_name(family, self.TAG, revision),
                "sha256": "f" * 64,
            }
        return index

    def test_first_packaging(self):
        notes = bsp.render_notes(self.index(), self.TAG)
        self.assertTrue(notes.startswith("RAKwireless's RUI3 BSPs at upstream tag `v4.3.0_400`"))
        self.assertIn("| `framework-rui3-nrf52` | `4.3.0+400` | "
                      "[RAK-nRF52-RUI](https://github.com/RAKWireless/RAK-nRF52-RUI/tree/v4.3.0_400) | "
                      "`0123456789ab` | `%s` |" % ("f" * 64), notes)
        self.assertIn("and %s compatibility patches:" % bsp._NUMBERS[len(bsp_patches.PATCH_NOTES)], notes)
        for name, text in bsp_patches.PATCH_NOTES:
            self.assertIn("- **%s:** %s" % (name, text), notes)
        self.assertIn("`tools/bsp.py package --tag v4.3.0_400 --git-root <clones>`", notes)
        self.assertIn("with the same contents", notes)
        self.assertNotIn("byte for byte", notes)
        self.assertIn("`bsp-v4.3.0_400.json`", notes)

    def test_revision(self):
        notes = bsp.render_notes(self.index(2), self.TAG, 2)
        self.assertTrue(notes.startswith("Revision 2 of the packages"))
        self.assertIn("the same upstream sources as `bsp-v4.3.0_400`", notes)
        self.assertIn("`4.3.0+400.2`", notes)
        self.assertIn("--tag v4.3.0_400 --revision 2 --git-root <clones>", notes)
        self.assertIn("at tag `bsp-v4.3.0_400-2`", notes)
        self.assertIn("as `bsp-v4.3.0_400-2`", bsp.render_notes(self.index(3), self.TAG, 3))

    def test_index_must_cover_every_family(self):
        index = self.index()
        del index["apollo3"]
        with self.assertRaises(SystemExit):
            bsp.render_notes(index, self.TAG)
        index = self.index()
        index["nrf52"]["upstream_tag"] = "v4.3.0_394"
        with self.assertRaises(SystemExit):
            bsp.render_notes(index, self.TAG)

    def test_every_patch_has_a_note(self):
        self.assertEqual(len(bsp_patches.PATCH_NOTES), 3)
        for name, text in bsp_patches.PATCH_NOTES:
            self.assertTrue(name and text.endswith("."), name)


class UpstreamTest(unittest.TestCase):
    STM, NRF, APOLLO = "RAKWireless/RAK-STM32-RUI", "RAKWireless/RAK-nRF52-RUI", "RAKWireless/RAK-APOLLO3-RUI"

    def test_newer_build_and_version(self):
        tags = {self.STM: ["v4.3.0_394", "v4.3.0_400", "v4.3.1_410"], self.NRF: ["v4.3.0_400", "v4.3.1_410"],
                self.APOLLO: ["v4.3.0_400"]}
        self.assertEqual(bsp.newer_tags(tags, "v4.3.0_394"), [
            ("v4.3.0_400", [self.APOLLO, self.STM, self.NRF]),
            ("v4.3.1_410", [self.STM, self.NRF]),
        ])

    def test_pinned_and_older_are_not_reported(self):
        tags = {self.STM: ["v4.3.0_394", "v4.3.0_400", "v4.2.3_380"]}
        self.assertEqual(bsp.newer_tags(tags, "v4.3.0_400"), [])

    def test_out_of_order_build_number(self):
        # v4.2.1_430 was tagged before v4.2.1_345: its build number is higher
        # than v4.3.0_394's, but its version is older.
        tags = {self.STM: ["v4.2.1_430", "v4.2.1_345", "v4.3.0_400"]}
        self.assertEqual(bsp.newer_tags(tags, "v4.3.0_394"), [("v4.3.0_400", [self.STM])])

    def test_same_version_lower_build_is_older(self):
        tags = {self.STM: ["v4.3.1_390"]}
        self.assertEqual(bsp.newer_tags(tags, "v4.3.0_394"), [("v4.3.1_390", [self.STM])])
        self.assertEqual(bsp.newer_tags({self.STM: ["v4.3.0_390"]}, "v4.3.0_394"), [])

    def test_other_major_and_other_names_ignored(self):
        tags = {self.STM: ["v5.0.2_350", "v5.0.0_300", "RUI_4.2-branch-test", "v4.3.0_400-rc1", "latest"],
                self.NRF: ["v3.9.0_999"]}
        self.assertEqual(bsp.newer_tags(tags, "v4.3.0_394"), [])

    def test_tag_on_only_some_repositories(self):
        tags = {self.STM: ["v4.3.0_420"], self.NRF: [], self.APOLLO: ["v4.3.0_420"]}
        self.assertEqual(bsp.newer_tags(tags, "v4.3.0_400"), [("v4.3.0_420", [self.APOLLO, self.STM])])

    def test_ls_remote_parsing(self):
        calls = []

        class Result(object):
            stdout = ("1111111111111111111111111111111111111111\trefs/tags/v4.3.0_400\n"
                      "2222222222222222222222222222222222222222\trefs/tags/v5.0.2_350\n"
                      "\n")

        def runner(cmd, **kwargs):
            calls.append(cmd)
            return Result()

        self.assertEqual(bsp.list_upstream_tags(self.STM, runner=runner), ["v4.3.0_400", "v5.0.2_350"])
        self.assertEqual(calls, [["git", "ls-remote", "--tags", "--refs",
                                  "https://github.com/RAKWireless/RAK-STM32-RUI.git"]])


if __name__ == "__main__":
    unittest.main()
