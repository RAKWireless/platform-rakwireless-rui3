"""
Tests for .github/scripts/compare_firmware.py, the cross-runner firmware
comparison of the CI build jobs.

    python -m unittest discover -s tests
"""

import contextlib
import importlib.util
import io
import os
import shutil
import tempfile
import unittest
import zipfile

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      ".github", "scripts", "compare_firmware.py")
_spec = importlib.util.spec_from_file_location("compare_firmware", SCRIPT)
compare_firmware = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compare_firmware)

APP = b"\x00\x01RUI3 system-info example\x00\x02\x03BUILD 20261126\x00\xff"


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def intel_hex(data, address=0x8000):
    lines = [":020000040000FA"]
    for offset in range(0, len(data), 16):
        chunk = data[offset:offset + 16]
        addr = address + offset
        record = bytes([len(chunk), addr >> 8 & 0xFF, addr & 0xFF, 0]) + chunk
        lines.append(":%s%02X" % (record.hex().upper(), (-sum(record)) & 0xFF))
    lines.append(":00000001FF")
    return ("\n".join(lines) + "\n").encode()


def dfu_zip(data):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("firmware.bin", data)
        z.writestr("manifest.json", '{"manifest": {}}')
    return out.getvalue()


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="compare-firmware-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.dir, *parts)


class CollectTest(TempDirTest):
    def test_collects_the_images_the_builder_emits(self):
        build = self.path("examples", "system-info", ".pio", "build", "rak11720")
        for name in ("firmware.elf", "firmware.bin", "firmware.hex", "firmware.map",
                     "firmware_Nonsecure_OTA_Package_UART.bin", "libFrameworkRUI3.a"):
            write(os.path.join(build, name), b"x")
        write(self.path("examples", "system-info", ".pio", "build", "rak4631", "firmware.zip"), b"z")
        write(self.path("examples", "lorawan-otaa", "platformio.ini"), b"")  # not built
        count = compare_firmware.collect(self.path("out"), self.path("examples"))
        self.assertEqual(count, 5)
        self.assertEqual(sorted(os.listdir(self.path("out", "system-info", "rak11720"))), [
            "firmware.bin", "firmware.elf", "firmware.hex", "firmware_Nonsecure_OTA_Package_UART.bin"])
        self.assertTrue(os.path.isfile(self.path("out", "system-info", "rak4631", "firmware.zip")))

    def test_several_folders(self):
        write(self.path("examples", "system-info", ".pio", "build", "rak3172", "firmware.bin"), b"a")
        write(self.path("projects", "file-paths", ".pio", "build", "rak3172", "firmware.bin"), b"b")
        with contextlib.redirect_stdout(io.StringIO()):
            status = compare_firmware.main(["collect", "--out", self.path("out"),
                                            self.path("examples"), self.path("projects")])
        self.assertEqual(status, 0)
        self.assertEqual(sorted(os.listdir(self.path("out"))), ["file-paths", "system-info"])

    def test_same_project_name_in_two_folders(self):
        write(self.path("examples", "system-info", ".pio", "build", "rak3172", "firmware.bin"), b"a")
        write(self.path("projects", "system-info", ".pio", "build", "rak3172", "firmware.bin"), b"b")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status = compare_firmware.main(["collect", "--out", self.path("out"),
                                            self.path("examples"), self.path("projects")])
        self.assertEqual(status, 1)
        self.assertIn("system-info", stderr.getvalue())
        self.assertFalse(os.path.exists(self.path("out")))

    def test_ota_pattern(self):
        self.assertTrue(compare_firmware.is_image("firmware_Nonsecure_OTA_Package_UART.bin"))
        self.assertFalse(compare_firmware.is_image("firmware_Nonsecure_OTA_Package_BLE.bin"))
        self.assertFalse(compare_firmware.is_image("firmware.map"))


class CompareTest(TempDirTest):
    RUNNERS = ("ubuntu-latest", "windows-latest", "macos-15")

    def publish(self, runner, images):
        for rel, data in images.items():
            write(self.path("artifacts", "firmware-" + runner, *rel.split("/")), data)

    def same_everywhere(self, images):
        for runner in self.RUNNERS:
            self.publish(runner, images)

    def report(self):
        return compare_firmware.compare(self.path("artifacts"))

    def test_identical(self):
        self.same_everywhere({
            "system-info/rak3172/firmware.bin": APP,
            "system-info/rak3172/firmware.hex": intel_hex(APP),
            "system-info/rak4631/firmware.zip": dfu_zip(APP),
            "system-info/rak3172/firmware.elf": b"not compared",
        })
        # An ELF that differs (host paths in debug sections) is not compared.
        write(self.path("artifacts", "firmware-windows-latest", "system-info", "rak3172", "firmware.elf"),
              b"D:\\a\\other")
        differing, report = self.report()
        self.assertEqual(differing, 0)
        self.assertIn("**All 3 images are identical on every runner.**", report)
        self.assertNotIn("firmware.elf`", report)
        self.assertIn("| Image | macos-15 | ubuntu-latest | windows-latest | Same |", report)

    def test_differing_image_with_strings_diff(self):
        self.same_everywhere({"system-info/rak3172/firmware.bin": APP})
        other = APP.replace(b"\xff", b"D:\\a\\project\\src\\main.cpp\x00")
        linux = APP.replace(b"\xff", b"/home/runner/work/src/main.cpp\x00")
        self.publish("ubuntu-latest", {"system-info/rak3172/firmware.bin": linux})
        self.publish("windows-latest", {"system-info/rak3172/firmware.bin": other})
        differing, report = self.report()
        self.assertEqual(differing, 1)
        self.assertIn("**1 of 1 images differ between runners or are missing.**", report)
        self.assertIn("### `system-info/rak3172/firmware.bin`: ubuntu-latest vs windows-latest "
                      "(only path strings differ)", report)
        self.assertIn("/home/runner/work/src/main.cpp", report)
        self.assertIn("D:\\a\\project\\src\\main.cpp", report)
        # macOS has neither path: its image differs from the reference by the
        # missing string only.
        self.assertIn("ubuntu-latest vs macos-15 (only path strings differ)", report)

    def test_code_difference_is_flagged(self):
        self.same_everywhere({"system-info/rak4631/firmware.hex": intel_hex(APP)})
        self.publish("macos-15", {"system-info/rak4631/firmware.hex":
                                  intel_hex(APP.replace(b"BUILD 20261126", b"BUILD 20261127"))})
        differing, report = self.report()
        self.assertEqual(differing, 1)
        self.assertIn("(**strings other than paths differ**)", report)
        self.assertIn("BUILD 20261127", report)
        self.assertIn("BUILD 20261126", report)

    def test_zip_members_are_searched(self):
        self.same_everywhere({"system-info/rak4631/firmware.zip": dfu_zip(APP)})
        self.publish("windows-latest", {"system-info/rak4631/firmware.zip": dfu_zip(APP + b"C:\\Users\\x\\y.c")})
        _, report = self.report()
        self.assertIn("C:\\Users\\x\\y.c", report)

    def test_missing_file(self):
        self.same_everywhere({"system-info/rak3172/firmware.bin": APP})
        self.publish("ubuntu-latest", {"system-info/rak11720/firmware_Nonsecure_OTA_Package_UART.bin": APP})
        differing, report = self.report()
        self.assertEqual(differing, 1)
        self.assertIn("| `system-info/rak11720/firmware_Nonsecure_OTA_Package_UART.bin` | missing | `", report)

    def test_a_runner_without_an_artifact_is_reported(self):
        self.same_everywhere({"system-info/rak3172/firmware.bin": APP})
        differing, report = compare_firmware.compare(self.path("artifacts"),
                                                     self.RUNNERS + ("macos-15-intel",))
        self.assertEqual(differing, 1)
        self.assertIn("**No artifact from macos-15-intel:**", report)
        self.assertIn("| `system-info/rak3172/firmware.bin` | `", report)
        self.assertIn("| missing | **no** |", report)
        # Every expected runner present: nothing to report.
        differing, report = compare_firmware.compare(self.path("artifacts"), self.RUNNERS)
        self.assertEqual(differing, 0)
        self.assertNotIn("No artifact", report)

    def test_artifacts_without_images_fail(self):
        self.same_everywhere({"system-info/rak3172/firmware.elf": b"not compared"})
        differing, report = self.report()
        self.assertEqual(differing, 1)
        self.assertIn("**No firmware images in the artifacts of", report)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(compare_firmware.main(["compare", self.path("artifacts"), "--strict"]), 1)

    def test_expect_option(self):
        self.same_everywhere({"system-info/rak3172/firmware.bin": APP})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = compare_firmware.main(["compare", self.path("artifacts"), "--strict",
                                          "--expect", "ubuntu-latest,macos-15-intel"])
        self.assertEqual(code, 1)
        self.assertIn("No artifact from macos-15-intel", out.getvalue())

    def test_strict_exit_code(self):
        self.same_everywhere({"system-info/rak3172/firmware.bin": APP})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(compare_firmware.main(["compare", self.path("artifacts"), "--strict"]), 0)
        self.publish("macos-15", {"system-info/rak3172/firmware.bin": APP + b"!"})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(compare_firmware.main(["compare", self.path("artifacts")]), 0)
            self.assertEqual(compare_firmware.main(["compare", self.path("artifacts"), "--strict"]), 1)

    def test_hex_decoding(self):
        write(self.path("a.hex"), intel_hex(APP))
        self.assertEqual(compare_firmware.image_bytes(self.path("a.hex")), b"\0" + APP)


if __name__ == "__main__":
    unittest.main()
