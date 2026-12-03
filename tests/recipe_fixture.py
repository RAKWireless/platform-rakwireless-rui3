"""
Lays out the resolver's fixture BSP (tests/fixtures/rui3_bsp) in a folder,
with the folders and files its recipes name. The resolver keeps include and
library folders only when they exist and looks libraries and linker scripts
up on disk, so they have to be real.
"""

import os
import shutil

FIXTURE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "rui3_bsp")

# What the fixture's recipes refer to, by its path below the BSP root. A name
# ending in "/" is a folder.
LAYOUT = (
    "cores/fixturecore/",
    "cores/fixturecore/extra/",
    "variants/alpha_variant/",
    "lib/",
    "lib/libfixture.a",
    "lib/fixture.ld",
)


def make_bsp(parent, missing=()):
    """Create the fixture BSP in parent/bsp and return its path. Entries of
    LAYOUT named in missing are left out."""
    root = os.path.join(parent, "bsp")
    os.makedirs(root)
    for name in ("platform.txt", "boards.txt"):
        shutil.copyfile(os.path.join(FIXTURE_DIR, name), os.path.join(root, name))
    for entry in LAYOUT:
        if entry in missing:
            continue
        path = os.path.join(root, *entry.rstrip("/").split("/"))
        if entry.endswith("/"):
            os.makedirs(path, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb"):
                pass
    return root
