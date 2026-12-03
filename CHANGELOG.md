# Changelog

All notable changes to the platform are listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

The platform version follows RUI3's major.minor: 4.3.x builds with RUI3 4.3.0, and the patch
number counts platform releases. The BSP packages each release uses are published separately,
as `bsp-<upstream tag>` releases.

## [Unreleased]

### Added

- Windows and macOS support. Uploads to all three MCU families were tested on Windows 11, from the
  command line and the PlatformIO IDE; on macOS, installing, building and finding the boards'
  ports were tested, uploads not yet. The README's new "Windows and macOS" section covers the
  install form for each OS (the archive URL on Windows, which needs no Git), USB drivers, port
  names, Windows path lengths, and Rosetta 2 on Apple Silicon.
- Continuous integration on Linux, Windows, an Intel Mac and an Apple Silicon Mac: the unit tests,
  a check of the generated board files, builds of both examples for every MCU family, and a
  comparison of the firmware images the four runners build, which fails when they differ. On
  Windows with long paths off, it also installs the platform from its archive URL without Git and
  builds in the profile folder of a user whose name has spaces, below a project folder with an
  accented letter, and checks the Windows path limits at their boundaries.
- Reproducible images: with `SOURCE_DATE_EPOCH` set (seconds since 1970), the firmware's build
  date and time are that moment in UTC instead of the local time, so the same sources give
  byte-identical images.
- Tests for the code that reads the BSP's build recipes: unit tests on a small hand-written BSP, and
  a snapshot of every board's compiler and linker settings, each menu option included, resolved
  from the pinned BSP and checked in CI. A BSP update shows in the snapshot's diff, board by board.
- Release workflows that prepare drafts for the maintainer to publish: BSP releases built from
  `master`, platform releases checked by clean installs on all four OSes, and a weekly check that
  opens an issue when RAKwireless tags a newer BSP.
- Maintainer commands in `tools/bsp.py`: `pinned`, `fetch`, `compare` (tarballs member by member),
  `notes`, `upstream` and `release-name`, and packaging revisions (`--revision`), for
  repackaging a BSP tag that already has a release. `tools/boards.py --pinned` checks the board
  files against the pinned BSP.
- `tools/hwtest.py`, a hardware session runner for Windows, macOS and Linux. It installs
  PlatformIO and the platform as a user would, builds the examples, uploads to the connected
  boards, and checks each one reports the build time of the new image (`AT+BUILDTIME=?`). The
  result is a Markdown report.

### Changed

- An upload without `upload_port` stops when more than one serial port has the board's USB ids,
  and lists them, instead of letting PlatformIO take the first. Boards with the same USB serial
  chip share their ids (every CH340 board, such as the RAK3172 and RAK11720, has `1A86:7523`), so
  PlatformIO could pick another board.
- The examples set `monitor_speed = 115200`. The serial monitor opened at PlatformIO's default of
  9600 baud, which shows garbage on boards with a USB serial chip.
- Uploads say why a port could not be opened: held by another program such as a serial monitor,
  not connected (with the list of ports present), or, on Linux, a missing group membership. A port
  that refuses access is tried again for 2 seconds, since Windows lists a new port before it can
  be opened.
- nRF52840 uploads: if the bootloader comes back under another port name after `at+boot`, the
  uploader follows it to the one new port with the board's USB ids, and never to a port without
  them. `nrf52_dfu.py upload --hwid VID:PID` does the same outside PlatformIO.
- Upload ports can be pyserial URLs, such as `spy://COM5` to show the traffic in the terminal or
  `rfc2217://host:port` for a port shared over the network. PlatformIO reads a `?` in
  `upload_port` as a wildcard, so URL options (`spy://COM5?file=trace.txt`) work only when the
  uploader scripts are run by hand.
- Windows: the platform stops before downloading a framework package that could not be unpacked
  because PlatformIO's folders are too deep for Windows' 259-character path limit (with long paths
  off, the default). The build stops in the same way before compiling when the project's build
  folder is too deep for the framework's object files. Both messages say what to change: turn on
  long paths or set a short `PLATFORMIO_CORE_DIR`, and a shorter project path or `build_dir`.
- The framework packages are revision 2 of `v4.3.0_400` (release `bsp-v4.3.0_400-2`, package
  version `4.3.0+400.2`), repackaged from the same upstream sources. The STM32WLE package leaves
  out STM32CubeWL's `Projects/` folder: ST's IDE example projects, which the build never reads
  and which held the package's deepest paths (182 characters, 137 without them). Images are
  byte-identical. An existing install is replaced on the next build.
- `tools/bsp.py package` refuses a package that would not install on Windows (paths deeper than
  150 characters, names that differ only in case, reserved names, forbidden characters, links),
  and records the deepest path in the release index. It also stops when the upstream archive does
  not unpack whole, as when names that differ only in case meet on a filesystem that ignores case.

### Fixed

- STM32WLE5 uploads: looking for the AT console's baud rate, the uploader now skips a rate the
  serial driver refuses, instead of stopping. macOS sets rates above 230400 through a separate
  call, which a driver can refuse.
- STM32WLE5 uploads: with AT command echo on (`ATE`), the RUI3 major-version check read the echoed
  query instead of the version, and so did not run.
- nRF52840: the DFU package (`firmware.zip`) built on Windows differed from the Linux and macOS
  one in a ZIP header field that records the host OS. It is now the same on every OS.
- A project whose folder path holds a space (`C:\Users\Anna Perez\...`, `~/My Projects/...`)
  failed to link on every OS: the linker's map-file argument was split at the space.
- On Windows, a project whose folder path holds an accented letter
  (`...\Documents\Proyectos de José\...`) failed to link: the linker read the map file's path
  from its command file in the Windows code page, and could not create it. The map file is now
  named relative to the project, like every other project file in the build commands.
- STM32WLE5 on Windows: firmware that uses `__FILE__` differed from the Linux and macOS build,
  because short compile commands kept backslashes in source paths (`src\main.cpp`). Every command
  now goes through a response file, where PlatformIO writes forward slashes.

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

[Unreleased]: https://github.com/RAKWireless/platform-rakwireless-rui3/compare/v4.3.0...HEAD
[4.3.0]: https://github.com/RAKWireless/platform-rakwireless-rui3/releases/tag/v4.3.0
