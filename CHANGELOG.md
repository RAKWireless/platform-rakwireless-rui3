# Changelog

All notable changes to the platform are listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

The platform version follows RUI3's major.minor: 4.3.x builds with RUI3 4.3.0, and the patch
number counts platform releases. The BSP packages each release uses are published separately,
as `bsp-<upstream tag>` releases.

## [Unreleased]

## [4.3.2] - 2026-12-10

### Added

- `tools/parity.py`, which builds a sketch with arduino-cli and with this platform and compares the two builds.
- nRF52 builds also write `firmware_full.hex` (SoftDevice, bootloader, settings and application), as the Arduino IDE does.
- Uploads over SWD with a debug probe: `cmsis-dap`, `stlink` and `jlink` on STM32WLE5 boards, `jlink` on Apollo3 boards.
- `pio run -t bootloader` writes the BSP's RUI3 bootloader over SWD, keeping the application and the settings.
- `pio debug` on STM32WLE5 and Apollo3 boards, with the MCUs' register descriptions (SVD).

### Changed

- BSP packages are now `bsp-v4.3.0_400-4`, which add the `-DSOFT_SE` flag RAK's RAK5010 board definition lacks.
- The system-info example also builds for `rak5010`.

### Fixed

- `rak5010` builds; it failed on `NUM_OF_KEYS`, in the Arduino IDE too. Not yet run on a board.

## [4.3.1] - 2026-12-03

### Added

- Windows and macOS support, with a "Windows and macOS" section in the README (macOS uploads not yet tested on hardware).
- CI on Linux, Windows and both Mac architectures, comparing their firmware and checking Windows path limits.
- Reproducible firmware with `SOURCE_DATE_EPOCH`.
- Tests and per-board snapshots for the code that reads the BSP's build recipes.
- Release workflows that draft BSP and platform releases, and a weekly check for new BSP tags.
- `tools/bsp.py` commands `pinned`, `fetch`, `compare`, `notes`, `upstream` and `release-name`, and packaging revisions.
- `tools/hwtest.py`, a hardware test runner for Windows, macOS and Linux.

### Changed

- Builds no longer show the warnings caused by slips in RAK's BSP headers and board defines; no other warning is hidden.
- Uploads without `upload_port` stop when several ports have the board's USB ids.
- The examples set `monitor_speed = 115200`.
- Upload errors say why a serial port could not be opened.
- nRF52840 uploads follow the bootloader to a new port name after `at+boot`.
- `upload_port` accepts pyserial URLs such as `spy://COM5` and `rfc2217://host:port`.
- Windows: installing and building stop with a clear message when a path would exceed 259 characters.
- BSP packages are now `bsp-v4.3.0_400-3`, without STM32CubeWL's unused `Projects/` folder and with an `#undef` before each macro the headers define twice.
- `tools/bsp.py package` refuses packages that would not install on Windows.

### Fixed

- STM32WLE5 uploads stopped when the serial driver refused a baud rate (seen on macOS).
- STM32WLE5 uploads skipped the RUI3 version check with AT echo on.
- nRF52840 `firmware.zip` built on Windows differed from the Linux and macOS one.
- Projects in a folder path with a space failed to link.
- Windows: projects in a folder path with an accented letter failed to link.
- STM32WLE5 on Windows: `__FILE__` strings had backslashes, so the firmware differed from Linux and macOS.

## [4.3.0] - 2026-11-25

First release, published as a pre-release: so far the platform has been used on Linux only.

### Added

- 17 boards in three MCU families, one board id per product:
  - STM32WLE5: `rak3172`, `rak3372`, `rak3272s`, `rak3172t`, `rak3172f`, `rak3172sip`,
    `rak3272sip`, `rak3272lpsip`, `rak11160`, `rak11162`, `rak2461`
  - nRF52840: `rak4630`, `rak4631`, `rak3401`, `rak5010`
  - Apollo3 Blue: `rak11720`, `rak11722`
- Builds with RAKwireless's RUI3 BSPs at `v4.3.0_400` (release `bsp-v4.3.0_400`), with the
  compiler and linker settings read from the BSPs' Arduino recipes at build time.
- The Arduino IDE's board menus as board options (`board_build.rui3.<menu> = <option>`).
- Upload over the board's USB serial port for every family, with no external tools: `nrfutil`
  (Nordic serial DFU) on nRF52840, `ymodem` on STM32WLE5, `amota` on Apollo3.
- STM32WLE5 uploads refuse a board that runs another RUI3 major version than the BSP, since a
  RUI3 5.x FUOTA bootloader cannot take a 4.x image (`upload_flags = --force` skips the check).
- `framework = arduino`: `.ino` and `.cpp` sketches, and Arduino libraries installed together
  with the libraries they depend on.
- Two patches applied while repackaging the BSPs. One guards the LoRaWAN FUOTA sources so they
  compile with 4.x; the other keeps a sketch's own `app.h` from replacing the variant's inside the
  BSP headers.
- Examples: `system-info` and `lorawan-otaa`.

[Unreleased]: https://github.com/RAKWireless/platform-rakwireless-rui3/compare/v4.3.2...HEAD
[4.3.2]: https://github.com/RAKWireless/platform-rakwireless-rui3/compare/v4.3.1...v4.3.2
[4.3.1]: https://github.com/RAKWireless/platform-rakwireless-rui3/compare/v4.3.0...v4.3.1
[4.3.0]: https://github.com/RAKWireless/platform-rakwireless-rui3/releases/tag/v4.3.0
