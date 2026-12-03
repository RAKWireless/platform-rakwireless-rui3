"""
Snapshot test of the recipe resolver against the real BSPs. Every board in
boards/ is resolved as builder/frameworks/rui3.py resolves it, with its
default options and then with each other option of each of its menus, and
the result is compared with tests/snapshots/resolver/<board>.json.

A change in any board's flags, defines, include folders or libraries fails
here: a resolver change shows what it moved, and a new BSP release shows
what RAK changed. When the change is intended, rewrite the snapshots and
review their diff:

    RUI3_UPDATE_SNAPSHOT=1 python -m unittest tests.test_rui3_snapshot

The defaults are also resolved with the Windows and macOS properties of the
recipes, which must select the same settings unless the snapshot records a
difference. That checks which properties each OS gets, not how its paths are
handled, so the snapshots are made and checked on Linux or macOS.

The test needs the pinned BSP packages (see bsp_source.py) and skips without
them, unless RUI3_SNAPSHOT_REQUIRED=1 (as in CI, which fetches them first) makes
a missing BSP a failure.
"""

import difflib
import glob
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "builder"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rui3_recipe  # noqa: E402
import bsp_source  # noqa: E402

BOARDS_DIR = os.path.join(ROOT, "boards")
SNAPSHOT_DIR = os.path.join(ROOT, "tests", "snapshots", "resolver")
UPDATE_ENV = "RUI3_UPDATE_SNAPSHOT"
REQUIRED_ENV = "RUI3_SNAPSHOT_REQUIRED"
UPDATE_COMMAND = "%s=1 python -m unittest tests.test_rui3_snapshot" % UPDATE_ENV
FIELDS = ("ccflags", "cflags", "cxxflags", "asflags", "warning_flags", "defines", "cpppath",
          "linkflags", "libpath", "libs", "ldscript", "unresolved")
HOSTS = ("linux", "windows", "macosx")
MAX_DIFF_LINES = 80


def boards():
    """[(board name, manifest)] for every board in boards/."""
    out = []
    for path in sorted(glob.glob(os.path.join(BOARDS_DIR, "*.json"))):
        with open(path, encoding="utf-8") as f:
            out.append((os.path.splitext(os.path.basename(path))[0], json.load(f)))
    return out


class Resolver(object):
    """Resolves boards as the build does, with paths written relative to
    the BSP ({bsp}) and the toolchain ({toolchain})."""

    def __init__(self, bsp_root, toolchain):
        self.bsp = rui3_recipe.Bsp(bsp_root)
        self.toolchain = toolchain
        self.roots = [(p, "{bsp}") for p in {os.path.normpath(self.bsp.root), self.bsp.root.replace("\\", "/")}]
        self.roots += [(p, "{toolchain}") for p in {os.path.normpath(toolchain), toolchain.replace("\\", "/")}]
        # The longest first, so a root inside another is replaced as itself.
        self.roots.sort(key=lambda item: -len(item[0]))

    def text(self, value):
        if value is None:
            return None
        for path, name in self.roots:
            value = value.replace(path, name)
        return value.replace("\\", "/")

    def resolve(self, upstream_board, options, arch, host_os="linux"):
        cfg = self.bsp.resolve(upstream_board, options, arch=arch, host_os=host_os,
                               tool_paths={"arm-none-eabi-gcc": self.toolchain})
        out = {"selections": dict(cfg.selections)}
        for field in FIELDS:
            value = getattr(cfg, field)
            if field == "defines":
                out[field] = [[name, self.text(v)] for name, v in value]
            elif field == "unresolved":
                out[field] = sorted(value)
            elif field == "ldscript":
                out[field] = self.text(value)
            else:
                out[field] = [self.text(v) for v in value]
        return out


def delta(base, other):
    """What other adds to, removes from or changes in base, field by field."""
    added, removed, changed = {}, {}, {}
    for field in FIELDS:
        a, b = base[field], other[field]
        if a == b:
            continue
        if isinstance(a, list) and isinstance(b, list):
            plus = [x for x in b if x not in a]
            minus = [x for x in a if x not in b]
            if plus:
                added[field] = plus
            if minus:
                removed[field] = minus
            if not plus and not minus:  # the same items in another order
                changed[field] = b
        else:
            changed[field] = b
    out = {"added": added, "removed": removed}
    if changed:
        out["changed"] = changed
    return out


def snapshot(name, manifest, resolver, tag):
    build = manifest["build"]
    upstream_board = build["rui3"]["board"]
    options = {k: v for k, v in build["rui3"].items() if k != "board"}
    arch = rui3_recipe.FAMILIES[build["core"]]["arch"]
    default = resolver.resolve(upstream_board, options, arch)

    option_deltas = {}
    for menu_id, menu in resolver.bsp.menus(upstream_board).items():
        for option_id in menu.options:
            if option_id == default["selections"][menu_id]:
                continue
            chosen = dict(options)
            chosen[menu_id] = option_id
            option_deltas["%s=%s" % (menu_id, option_id)] = delta(
                default, resolver.resolve(upstream_board, chosen, arch))

    hosts = {}
    for host_os in HOSTS:
        other = resolver.resolve(upstream_board, options, arch, host_os=host_os)
        if other != default:
            hosts[host_os] = delta(default, other)

    return {
        "board": name,
        "upstream_board": upstream_board,
        "bsp": tag,
        "default": default,
        "options": option_deltas,
        "hosts": hosts,
    }


def dumps(data):
    return json.dumps(data, indent=2) + "\n"


def write_snapshot(path, data):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(dumps(data).replace("\n", "\r\n"))


@unittest.skipIf(os.sep == "\\", "the resolver snapshots are made and checked on Linux or macOS")
class SnapshotTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pin = bsp_source.pinned()
        cls.boards = boards()
        cls.tmp = tempfile.mkdtemp(prefix="rui3-snapshot-")
        toolchain = os.path.join(cls.tmp, "toolchain")
        cls.resolvers = {}
        try:
            for _, manifest in cls.boards:
                core = manifest["build"]["core"]
                if core not in cls.resolvers:
                    root = bsp_source.pinned_bsp(bsp_source.family_of_core(core))
                    cls.resolvers[core] = Resolver(root, toolchain)
        except unittest.SkipTest as exc:
            shutil.rmtree(cls.tmp, True)
            if os.environ.get(REQUIRED_ENV) == "1":
                raise AssertionError("%s=1, but %s" % (REQUIRED_ENV, exc))
            raise

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def test_every_board_matches_its_snapshot(self):
        update = os.environ.get(UPDATE_ENV) == "1"
        if update:
            os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        for name, manifest in self.boards:
            with self.subTest(board=name):
                actual = snapshot(name, manifest, self.resolvers[manifest["build"]["core"]], self.pin["tag"])
                path = os.path.join(SNAPSHOT_DIR, name + ".json")
                if update:
                    write_snapshot(path, actual)
                    continue
                if not os.path.isfile(path):
                    self.fail("%s has no snapshot; create it with: %s" % (name, UPDATE_COMMAND))
                with open(path, encoding="utf-8") as f:
                    expected = json.load(f)
                if actual != expected:
                    lines = list(difflib.unified_diff(
                        dumps(expected).splitlines(), dumps(actual).splitlines(),
                        "tests/snapshots/resolver/%s.json" % name, "resolved now", lineterm=""))
                    if len(lines) > MAX_DIFF_LINES:
                        lines = lines[:MAX_DIFF_LINES] + ["... %d more lines" % (len(lines) - MAX_DIFF_LINES)]
                    self.fail("the resolver's result for %s differs from its snapshot:\n%s\n"
                              "If the change is intended (a new BSP, or a resolver change), rewrite the "
                              "snapshots with `%s` and review their diff."
                              % (name, "\n".join(lines), UPDATE_COMMAND))

    def test_every_snapshot_has_a_board(self):
        names = {name for name, _ in self.boards}
        stale = sorted(os.path.splitext(f)[0] for f in os.listdir(SNAPSHOT_DIR)
                       if f.endswith(".json") and os.path.splitext(f)[0] not in names) \
            if os.path.isdir(SNAPSHOT_DIR) else []
        if stale and os.environ.get(UPDATE_ENV) == "1":
            for name in stale:
                os.remove(os.path.join(SNAPSHOT_DIR, name + ".json"))
            stale = []
        self.assertEqual(stale, [], "snapshots of boards that are no longer in boards/; delete them "
                                    "or run `%s`" % UPDATE_COMMAND)


if __name__ == "__main__":
    unittest.main()
