# RAKwireless RUI3 platform for PlatformIO

[![CI](https://github.com/RAKWireless/platform-rakwireless-rui3/actions/workflows/ci.yml/badge.svg)](https://github.com/RAKWireless/platform-rakwireless-rui3/actions/workflows/ci.yml)

Build and upload [RUI3](https://docs.rakwireless.com/product-categories/software-apis-and-libraries/rui3/)
firmware for RAKwireless WisDuo modules and WisBlock Cores with
[PlatformIO](https://platformio.org), for all three RUI3 MCU families:

- **STM32WLE5**: RAK3172 and the boards built around it
- **nRF52840**: RAK4630 / RAK4631, RAK3401, RAK5010
- **Apollo3 Blue**: RAK11720 / RAK11722

The platform builds with RAKwireless's own RUI3 board support packages (BSPs), the ones the
Arduino IDE installs, and reads their compiler and linker settings from the BSP itself at build
time. A PlatformIO build uses the same sources, flags and libraries as the Arduino IDE, and a new
RUI3 release needs no hand-made build settings.

- One platform for every RUI3 board, with one board id per product (`rak3172`, `rak4631`, `rak11722`, ...)
- The Arduino IDE's menu options (LoRaWAN regions, debug level, ...) as board options in `platformio.ini`
- Upload over the board's USB serial port for every family, without nrfutil, RAK's uploaders or
  any other tool to install
- Arduino-style sketches (`.ino` or `.cpp`) with the RUI3 `api.*` calls, `Serial`, `Wire`, `SPI`, ...,
  and Arduino libraries from the PlatformIO registry, installed with the libraries they depend on

## Requirements

- [PlatformIO Core](https://docs.platformio.org/en/latest/core/installation/) 6.1 or later, on its
  own or inside the PlatformIO IDE extension for VS Code
- For uploads, the board's USB port: native USB on nRF52840 boards, the CH340 USB-UART bridge of the
  WisBlock Core or breakout board on STM32WLE5 and Apollo3 boards (or a USB-UART adapter wired to
  the AT command UART of a bare WisDuo module)
- Git, to install the platform from its Git URL. On Windows, install it from its archive URL
  instead, which needs no Git (see [Windows and macOS](#windows-and-macos))
- On a Mac with Apple Silicon, Rosetta 2

The platform needs no other tools: the toolchain and the BSP of the board's MCU family are
downloaded on the first build.

## Quick start

`platformio.ini`:

```ini
[env:rak4631]
platform = https://github.com/RAKWireless/platform-rakwireless-rui3.git#v4.3.2
board = rak4631
framework = arduino
monitor_speed = 115200
```

`src/main.cpp`:

```cpp
#include "Arduino.h"

void setup()
{
    Serial.begin(115200);
}

void loop()
{
    Serial.print("Hello from ");
    Serial.println(api.system.modelId.get());
    delay(5000);
}
```

`framework = arduino` selects RAKwireless's RUI3 BSP, not another Arduino core: RUI3 provides
the Arduino API, and `arduino` is the name PlatformIO needs to handle Arduino libraries (see
[Libraries](#libraries)).

Then:

```bash
pio run                  # build
pio run -t upload        # build and upload
pio device monitor       # serial monitor
```

## Installing the platform

### From the repository

Name the repository in each environment, pinned to a release tag:

```ini
platform = https://github.com/RAKWireless/platform-rakwireless-rui3.git#v4.3.2
```

Without `#v4.3.2`, PlatformIO uses the latest commit of the default branch. The platform version
follows RUI3's: platform 4.3.x builds with RUI3 4.3.0.

PlatformIO needs Git for that URL. Without Git, as on most Windows machines, use the release's
archive instead, which PlatformIO downloads and unpacks by itself:

```ini
platform = https://github.com/RAKWireless/platform-rakwireless-rui3/archive/refs/tags/v4.3.2.zip
```

To install it once for all projects instead, and then refer to it by name:

```bash
pio pkg install -g -p https://github.com/RAKWireless/platform-rakwireless-rui3.git#v4.3.2
```

```ini
platform = rakwireless-rui3
```

### From a local copy

To try changes to the platform itself, clone it and point the project at the folder:

```ini
platform = symlink:///home/me/platform-rakwireless-rui3
```

`symlink://` uses the folder in place, so edits apply on the next build. `file://` would copy
the whole folder into `~/.platformio/platforms` instead, `.git` included.

A local copy downloads the BSPs from the repository's releases, like an installed platform. To
build them yourself, see [Development](#development).

## Supported boards

<!-- generated:boards -->
<!-- From the boards.txt files of RUI3 v4.3.0_400. Run tools/boards.py instead of editing. -->

| `board =` | Product | MCU | Flash | RAM | Upload |
|---|---|---|---|---|---|
| `rak3172` | [RAK3172 WisDuo Module](https://docs.rakwireless.com/product-categories/wisduo/rak3172-module) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak3372` | [RAK3372 WisBlock Core (RAK3172)](https://docs.rakwireless.com/product-categories/wisblock/rak3372) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak3272s` | [RAK3272S Breakout Board (RAK3172)](https://docs.rakwireless.com/product-categories/wisduo/rak3272s-breakout-board) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak3172t` | [RAK3172-T WisDuo Module](https://docs.rakwireless.com/product-categories/wisduo/rak3172-module) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak3172f` | [RAK3172-F WisDuo Module](https://docs.rakwireless.com/product-categories/wisduo/rak3172-module) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak3172sip` | [RAK3172-SiP WisDuo SiP](https://docs.rakwireless.com/product-categories/wisduo/rak3172-sip) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak3272sip` | [RAK3272-SiP Breakout Board (RAK3172-SiP)](https://docs.rakwireless.com/product-categories/wisduo/rak3272-sip-breakout-board) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak3272lpsip` | RAK3272LP-SiP Breakout Board | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak11160` | [RAK11160 WisDuo Module](https://docs.rakwireless.com/product-categories/wisduo/rak11160-module) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak11162` | [RAK11162 WisBlock Core (RAK11160)](https://docs.rakwireless.com/product-categories/wisblock/rak11162) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak2461` | [RAK2461 WisNode](https://docs.rakwireless.com/product-categories/wisnode/rak2461) | STM32WLE5 | 196 KB | 47 KB | `ymodem` |
| `rak4630` | [RAK4630 WisDuo Module](https://docs.rakwireless.com/product-categories/wisduo/rak4630-module) | nRF52840 | 544 KB | 201 KB | `nrfutil` |
| `rak4631` | [RAK4631 WisBlock Core (RAK4630)](https://docs.rakwireless.com/product-categories/wisblock/rak4631) | nRF52840 | 544 KB | 201 KB | `nrfutil` |
| `rak3401` | [RAK3401 WisBlock Core](https://docs.rakwireless.com/product-categories/wisblock/rak3401) | nRF52840 | 544 KB | 201 KB | `nrfutil` |
| `rak5010` | [RAK5010 WisTrio NB-IoT Tracker](https://docs.rakwireless.com/product-categories/wistrio/rak5010) | nRF52840 | 544 KB | 201 KB | `nrfutil` |
| `rak11720` | [RAK11720 WisDuo Module](https://docs.rakwireless.com/product-categories/wisduo/rak11720-module) | Apollo3 Blue | 896 KB | 383 KB | `amota` |
| `rak11722` | [RAK11722 WisBlock Core (RAK11720)](https://docs.rakwireless.com/product-categories/wisblock/rak11722) | Apollo3 Blue | 896 KB | 383 KB | `amota` |
<!-- /generated:boards -->

A WisDuo module and the WisBlock Core built around it (for example `rak4630` and `rak4631`)
build the same firmware: pick the board you have. Product names link to their documentation.

RAK's board definition for the RAK5010 lacks `-DSOFT_SE`, so it does not compile with RUI3 4.2.3
or 4.3.0, in the Arduino IDE either. The BSP packages add the flag, which adds no code to RAK5010
firmware, so `rak5010` builds here. It has not been run on a board.

### Board options

Each board has the options of the Arduino IDE's board menus. Set them per environment with
`board_build.rui3.<option>`, using either the value id or its label (case does not matter):

```ini
[env:rak3172]
platform = https://github.com/RAKWireless/platform-rakwireless-rui3.git#v4.3.2
board = rak3172
framework = arduino
board_build.rui3.supportcn470 = on
board_build.rui3.debug = l2
```

Defaults, in **bold**, are the Arduino IDE's. The build prints the options it applied, and an
unknown option or value fails the build with the list of valid ones.

<!-- generated:board-options -->
<!-- From the boards.txt files of RUI3 v4.3.0_400. Run tools/boards.py instead of editing. -->

#### `rak3172`, `rak3372`, `rak3272s`, `rak3172t`, `rak3172f`, `rak3172sip`, `rak3272sip`, `rak3272lpsip`, `rak11160`, `rak11162`, `rak2461`, `rak11720`, `rak11722`

| Option | Menu | Values |
|---|---|---|
| `debug` | Debug | **`l0` Level 0 (Release)**<br>`l1` Level 1 (Error Message)<br>`l2` Level 2 (Full Debug)<br>`l3` Level 3 (Segger SystemView) |
| `supportat` | Support AT | **`1` On**<br>`2` Off |
| `supportlora` | Support LoRaWAN | **`1` Support LoRaWAN and LoRa P2P**<br>`2` Support LoRaWAN<br>`3` Support LoRa P2P<br>`4` Not Support |
| `supportas923` | Support LoRaWAN Region AS923 | **`1` On**<br>`2` Off |
| `supportau915` | Support LoRaWAN Region AU915 | **`1` On**<br>`2` Off |
| `supportcn470` | Support LoRaWAN Region CN470 | **`2` Off**<br>`1` On |
| `supportcn779` | Support LoRaWAN Region CN779 | **`2` Off**<br>`1` On |
| `supporteu433` | Support LoRaWAN Region EU433 | **`2` Off**<br>`1` On |
| `supporteu868` | Support LoRaWAN Region EU868 | **`1` On**<br>`2` Off |
| `supportkr920` | Support LoRaWAN Region KR920 | **`1` On**<br>`2` Off |
| `supportin865` | Support LoRaWAN Region IN865 | **`1` On**<br>`2` Off |
| `supportus915` | Support LoRaWAN Region US915 | **`1` On**<br>`2` Off |
| `supportru864` | Support LoRaWAN Region RU864 | **`1` On**<br>`2` Off |
| `supportla915` | Support LoRaWAN Region LA915 | **`1` On**<br>`2` Off |

#### `rak4630`, `rak4631`

| Option | Menu | Values |
|---|---|---|
| `softdevice` | Bootloader | **`s140v6` 0.3.2 SoftDevice s140 7.2.0** |
| `debug` | Debug | **`l0` Level 0 (Release)**<br>`l1` Level 1 (Error Message)<br>`l2` Level 2 (Full Debug)<br>`l3` Level 3 (Segger SystemView) |
| `supportnfc` | Support NFC | **`1` Disable**<br>`2` Enable |
| `supportat` | Support AT | **`1` On**<br>`2` Off |
| `supportlora` | Support LoRaWAN | **`1` Support LoRaWAN and LoRa P2P**<br>`2` Support LoRaWAN<br>`3` Support LoRa P2P<br>`4` Not Support |
| `supportas923` | Support LoRaWAN Region AS923 | **`1` On**<br>`2` Off |
| `supportau915` | Support LoRaWAN Region AU915 | **`1` On**<br>`2` Off |
| `supportcn470` | Support LoRaWAN Region CN470 | **`2` Off**<br>`1` On |
| `supportcn779` | Support LoRaWAN Region CN779 | **`2` Off**<br>`1` On |
| `supporteu433` | Support LoRaWAN Region EU433 | **`2` Off**<br>`1` On |
| `supporteu868` | Support LoRaWAN Region EU868 | **`1` On**<br>`2` Off |
| `supportkr920` | Support LoRaWAN Region KR920 | **`1` On**<br>`2` Off |
| `supportin865` | Support LoRaWAN Region IN865 | **`1` On**<br>`2` Off |
| `supportus915` | Support LoRaWAN Region US915 | **`1` On**<br>`2` Off |
| `supportru864` | Support LoRaWAN Region RU864 | **`1` On**<br>`2` Off |
| `supportla915` | Support LoRaWAN Region LA915 | **`1` On**<br>`2` Off |

#### `rak3401`

| Option | Menu | Values |
|---|---|---|
| `softdevice` | Bootloader | **`s140v6` 0.3.2 SoftDevice s140 7.2.0** |
| `debug` | Debug | **`l0` Level 0 (Release)**<br>`l1` Level 1 (Error Message)<br>`l2` Level 2 (Full Debug)<br>`l3` Level 3 (Segger SystemView) |
| `supportnfc` | Support NFC | **`1` Disable**<br>`2` Enable |
| `supportat` | Support AT | **`1` On**<br>`2` Off |

#### `rak5010`

| Option | Menu | Values |
|---|---|---|
| `softdevice` | Bootloader | **`s140v6` 0.3.2 SoftDevice s140 7.2.0** |
| `debug` | Debug | **`l0` Level 0 (Release)**<br>`l1` Level 1 (Error Message)<br>`l2` Level 2 (Full Debug)<br>`l3` Level 3 (Segger SystemView) |
| `auto_display_cellular_response` | Auto Display Cellular Response | **`1` Off**<br>`2` On |
| `supportat` | Support AT | **`1` On**<br>`2` Off |
<!-- /generated:board-options -->

## Uploading

`pio run -t upload` builds the firmware and uploads it over the board's serial port (or with a
debug probe, see [Over SWD](#over-swd-with-a-debug-probe)). The uploader
first sends `at+boot`, which makes the running RUI3 firmware restart into its bootloader, then
sends the image in the bootloader's protocol. This works whether the sketch leaves the port to
the AT command console or uses it for its own data. There is no button to press.

| MCU | `upload_protocol` | Image | Protocol |
|---|---|---|---|
| nRF52840 | `nrfutil` | `firmware.zip` | Nordic serial DFU with a signed package, as nrfutil and the Arduino IDE make it |
| STM32WLE5 | `ymodem` | `firmware.bin` | YMODEM, as RAK's `uploader_ymodem` sends it |
| Apollo3 | `amota` | `firmware_Nonsecure_OTA_Package_UART.bin` | Ambiq's AMOTA over UART, as the BSP's update script sends it |

Each is the board's default; all images are written to `.pio/build/<env>/`. nRF52840 builds also
write `firmware_full.hex`, as the Arduino IDE writes `<sketch>_full.hex`: the SoftDevice, the
bootloader, its settings page and the application in one file, which a probe can write to an
empty chip.

PlatformIO finds the port from the board's USB ids. Boards with the same USB serial chip share
them: every board with a CH340 (the RAK3172 family, RAK11720, ...) has `1A86:7523`, and every
nRF52840 board `1915:521F`. When more than one connected port has the board's ids, the upload
stops and lists them, rather than guess. Then name the port, or pick it with the port button in
the PlatformIO IDE's status bar:

```ini
upload_port = /dev/ttyUSB0    ; COM5 on Windows, /dev/cu.usbserial-120 on macOS
```

An STM32WLE5 board whose AT console runs at another baud rate (`AT+BAUD`) is found automatically.

### Boards that run RUI3 5.x

A board that came with RUI3 5.x can have a different bootloader. On STM32WLE5 boards, the 5.x
FUOTA bootloader keeps the LoRaWAN stack in a flash partition of its own and installs only the
first 92 KB of a 4.x image, while acknowledging all of it: the board no longer starts and needs
an SWD probe to recover (see [Recovering a board](#recovering-a-board)). The STM32WLE5 uploader
therefore asks the board for its version
(`AT+VER=?`) and refuses one that runs another RUI3 major version than the BSP it builds with. To
upload anyway:

```ini
upload_flags = --force
```

### Over SWD, with a debug probe

A debug probe on the board's SWD pins (SWDIO, SWCLK, GND and the 3.3 V reference; RAK's
documentation for each module shows where they are) writes the firmware directly to the flash,
without the bootloader's help. It reaches a board whose sketch never answers `at+boot`, or whose
bootloader cannot take an upload.

| MCU | `upload_protocol` | Probe tool |
|---|---|---|
| STM32WLE5 | `cmsis-dap` (RAKDAP1 and other CMSIS-DAP probes), `stlink`, `jlink` | OpenOCD, or SEGGER's J-Link software |
| Apollo3 | `jlink` | SEGGER's J-Link software (PlatformIO's OpenOCD has no Apollo3 support) |

```ini
upload_protocol = cmsis-dap
```

PlatformIO installs the probe tool the first time. The upload writes `firmware.hex` and what the
RUI3 bootloader needs to start it, as a serial upload leaves it: on STM32WLE5 the "start the app"
flag, on Apollo3 it clears the flag `at+boot` sets. It does not touch the bootloader or the
settings (LoRaWAN keys, factory defaults, user data). `upload_flags` are passed to the probe tool,
one argument per line:

```ini
upload_flags =
  -c
  adapter speed 1000
```

### Recovering a board

`pio run -t bootloader` writes the BSP's RUI3 bootloader over SWD, with the probe set in
`upload_protocol`; it prints what it erases and writes before it starts. It keeps the application
and the settings, so a board that only lost its bootloader starts again, and serial uploads work
again afterwards.

- **STM32WLE5**: erases the bootloader area (`0x08000000`–`0x08005FFF`) and writes
  `bootloader_stm32wle5xx.hex` and the "start the app" flag.
- **Apollo3**: writes `bootloader_apollo3_rak11720.hex` and clears the bootloader's flag; Ambiq's
  own boot loader below it is not touched.

An STM32WLE5 board with the RUI3 5.x FUOTA bootloader, or a new chip without a bootloader, needs
this before an SWD upload of a 4.x application: the upload writes the application only. On a
RAK3172 that came with RUI3 5.0.2, the 4.x application then kept the board's DevEUI and LoRaWAN
settings.

### Without PlatformIO

The uploaders are plain Python scripts (they need [pyserial](https://pypi.org/project/pyserial/),
which PlatformIO already includes):

```bash
python builder/nrf52_dfu.py upload --port /dev/ttyACM0 .pio/build/rak4631/firmware.zip
python builder/stm32_ymodem.py --port /dev/ttyUSB0 .pio/build/rak3172/firmware.bin
python builder/apollo3_ota.py upload --port /dev/ttyUSB0 .pio/build/rak11722/firmware_Nonsecure_OTA_Package_UART.bin
```

## Debugging

`pio debug` and the PlatformIO IDE's debugger work with the same probes, on the boards that list
them for upload (STM32WLE5 and Apollo3):

```ini
debug_tool = cmsis-dap
```

Before a session, PlatformIO builds the firmware in debug mode and uploads it with the
environment's `upload_protocol`, serial or SWD: the RUI3 bootloader starts an application only
with the flag an upload sets, which the debugger's own loading would not write. With
`upload_protocol` set to the probe too, no serial port is needed. The session stops at the
sketch's `setup()`; the peripheral registers are shown from the MCU's SVD file.

The debug build keeps the BSP's optimization (`-Os`, with debug information): the STM32WLE5
firmware already fills about 90% of its flash. Variables that the optimizer keeps in registers
can show as `<optimized out>`. A project can choose its own flags with `debug_build_flags`.

## Serial monitor and AT commands

RUI3's serial console runs at 115200 baud. With a local echo, AT commands can be typed straight
into `pio device monitor`:

```ini
monitor_speed = 115200
monitor_echo = yes
```

Without `monitor_speed`, the monitor opens at PlatformIO's default of 9600 baud, which shows
garbage on boards with a USB serial chip. The examples set it.

`AT+VER=?` shows the firmware version and `AT+BUILDTIME=?` the time it was built, which tells
whether an upload took.

## Windows and macOS

The platform works the same on Linux, Windows (x64) and macOS, on Intel and Apple Silicon Macs.
What differs between them:

**Installing.** On Windows, install the platform from its archive URL, which needs no Git (see
[Installing the platform](#installing-the-platform)). On macOS, Git comes with Apple's Command Line
Tools; install them with `xcode-select --install` if `git --version` asks for them.

**USB drivers.** nRF52840 boards use the operating system's own USB serial driver. For the CH340 of
the STM32WLE5 and Apollo3 boards, Windows installs WCH's driver from Windows Update when the board
is first plugged in (the port shows as `USB-SERIAL CH340`); without internet access, install WCH's
CH341SER driver by hand. macOS has a CH340 driver built in, and WCH's own macOS driver works too.
Uploads find the board by its USB ids, whichever driver gives the port.

**Port names:**

| | nRF52840 (native USB) | CH340 |
|---|---|---|
| Windows | `COM3` | `COM4` |
| macOS | `/dev/cu.usbmodem<serial number>1` | `/dev/cu.usbserial-<location>` (Apple's driver), `/dev/cu.wchusbserial<...>` (WCH's) |
| Linux | `/dev/ttyACM0` | `/dev/ttyUSB0` |

**Serial monitor.** Close it before uploading. On Windows a serial port has one owner, so while a
monitor holds it the upload cannot open it, and stops after a few seconds saying so. On Linux and
macOS nothing stops two programs from opening the same port, and the monitor could take the
bootloader's answers from the uploader.

**Path lengths on Windows.** Windows limits paths to 259 characters unless long paths are turned on,
and the compiler that builds RUI3 (ARM's GCC 9) cannot use longer paths even then. The platform
checks before it downloads a framework package and again before it compiles, and stops with a
message that says what to change: turn on long paths, or move PlatformIO's folder to a short path
with the `PLATFORMIO_CORE_DIR` environment variable (such as `C:\pio`); and for the build, move the
project to a shorter folder or set a short `build_dir`. As a guide, with long paths off PlatformIO's
folder can be about 70 characters long and a project folder about 100, so the usual
`C:\Users\<name>\.platformio` and `C:\Users\<name>\Documents\PlatformIO\Projects\<project>` fit.

**Accented letters on Windows.** PlatformIO's folder needs a path with only ASCII letters (see
[Troubleshooting](#troubleshooting)); projects can have accented letters in their path.

**Apple Silicon.** The toolchain PlatformIO provides for RUI3 (GCC 9) is built for Intel Macs and
runs through Rosetta 2. Without Rosetta 2 the compiler cannot start (macOS reports "Bad CPU type in
executable"); install it with `softwareupdate --install-rosetta`.

**What has been tested.** Every change is built in CI on Linux, Windows, an Intel Mac and an Apple
Silicon Mac, and the four give byte-identical firmware. Uploads to all three MCU families
(RAK3172, RAK4631 and RAK11720) have been tested on Linux and on Windows 11, on Windows also from
the PlatformIO IDE. On macOS 15 (Intel), installing, building and finding the boards'
ports have been tested, but not uploads yet. The uploaders are the same Python code on every OS,
and their tests run on both CI Macs against simulated boards.

## Libraries

Add Arduino libraries with `lib_deps`, by registry name, Git URL or ZIP URL (RAKwireless's own
RUI3 libraries are ZIP files on its download server):

```ini
lib_deps =
    adafruit/Adafruit SHT31 Library
    https://downloads.rakwireless.com/RUI/RUI3/Library/RAKwireless_RAK1901_Temperature_and_Humidity_SHTC3.zip
```

PlatformIO also installs the libraries these depend on, as the Arduino IDE's "Install all" does:
Adafruit SHT31 brings Adafruit BusIO.

**Why the framework is `arduino`.** PlatformIO decides by framework name which libraries a project
can use. It counts every library described by a `library.properties` file, and every dependency
such a file lists in `depends=`, as made for `arduino` only. With any other framework name, for
example `framework = rui3`, it would install the libraries named in `lib_deps` but silently skip
the ones they depend on, and the build would then fail on a missing header
(`Adafruit_I2CDevice.h: No such file or directory`). That check runs before the build starts, so
the platform cannot work around it under another name.

A library builds if it sticks to the Arduino API; one written for another core's internals (AVR
registers, ESP-IDF calls, ...) does not. Libraries made only for other frameworks are left out
(see [Troubleshooting](#troubleshooting)).

## Using another RUI3 release

The platform pins one RUI3 release per version. A project can build with another one by pointing
the framework package at a BSP tarball (see [Development](#development) to make one):

```ini
platform_packages =
    framework-rui3-nrf52 @ file:///path/to/framework-rui3-nrf52-v4.2.3_363.tar.gz
```

The packages are `framework-rui3-stm32wle`, `framework-rui3-nrf52` and `framework-rui3-apollo3`.

## Examples

- [`examples/system-info`](examples/system-info): prints the API version, firmware version, model
  and chip id every 10 seconds
- [`examples/lorawan-otaa`](examples/lorawan-otaa): joins a LoRaWAN network with OTAA and sends
  an uplink counter (set your keys and region in `src/main.cpp` first)

The examples refer to the platform by name, so install it first (see
[Installing the platform](#installing-the-platform)), then:

```bash
cd examples/system-info
pio run -e rak4631 -t upload
```

In the PlatformIO IDE, pick your board's environment (`env:rak4631`) in the status bar first: code
navigation, such as go to definition, follows the environment picked there.

## Troubleshooting

**Where did the warnings from RAK's headers go?** Earlier versions showed warnings such as
`"PIN_SPI_MISO" redefined` or `ISO C++11 requires whitespace after the macro name` in every file
that included RAK's headers. Both come from slips in RAK's BSP: headers that define a macro a
second time, and board defines with a malformed name. The platform now fixes them instead of
hiding them. The BSP packages have an `#undef` before each of those redefinitions, and the
malformed defines reach the compiler through a generated header
(`-include .../FrameworkRUI3Defines/rui3_defines.h` in `pio run -v`), with the same macros.
Every other warning still shows, including the ones your code causes inside RAK's macros and
templates, such as `constrain()` or `max()` with mixed signed and unsigned values. One side
effect: if your code defines one of the macros RAK redefines, such as `LED_BUILTIN`, before
including `Arduino.h`, RAK's definition replaces yours without a warning.

**A library's header is not found.** Check that the environment says `framework = arduino`:
under any other name, PlatformIO skips the libraries that Arduino libraries depend on (see
[Libraries](#libraries)). PlatformIO also leaves out libraries made only for other frameworks
(a `library.json` that lists only `espidf`, `mbed`, ...); `pio run -v` names them: `Framework
incompatible library ...`. If one does work with RUI3, include it anyway with:

```ini
lib_compat_mode = off
```

**A function is "not declared in this scope" in a `.cpp` file.** As in the Arduino IDE, only
`.ino` files get prototypes generated for their functions. In `.cpp` files, declare a function
before its first use.

**On Windows, every build fails with "No such file or directory" for the BSP's files.** Look at
the path in the message for letters outside plain ASCII, such as accents in a user name
(`C:/Users/José/.platformio/...`). On Windows the platform passes every compiler command through
a command file, and the compiler cannot open paths with such letters from it. Move PlatformIO's
folder to a plain path: set the environment variable `PLATFORMIO_CORE_DIR` to a folder such as
`C:\pio`, then open a new terminal or restart the IDE (PlatformIO installs its platforms and
packages there again). Your projects can stay where they are. If builds still fail, point the
`TEMP` and `TMP` environment variables at a plain path too, such as `C:\pio\tmp`.

**The upload cannot find the board, or stops because several ports have its USB ids.** Set
`upload_port` (see [Uploading](#uploading)), and close any serial monitor that holds the port.

**In the PlatformIO IDE, go to definition opens another board's files.** The IDE sets up code
navigation for one environment of the project: the one picked in the status bar, or by default
the first in `platformio.ini` (or the first of `default_envs`). In a project for several boards,
pick your board's environment there; the IDE then indexes that board's BSP.

**An upload was interrupted.** The board stays in its bootloader. Run the upload again: the
uploaders also work with a board that is already in its bootloader.

**A sketch that hangs or crashes at start cannot be replaced.** The uploaders reach the
bootloader through the running firmware (`at+boot`). If the sketch never gets far enough to
answer, enter the bootloader the way your board's documentation describes, or upload over SWD
(see [Over SWD, with a debug probe](#over-swd-with-a-debug-probe)).

**The upload is refused: "the board runs RUI_5..."** The board has RUI3 5.x and may have a
bootloader that cannot take a 4.x image; see [Boards that run RUI3 5.x](#boards-that-run-rui3-5x).

**`api.system.firmwareVersion.get()` still shows the old version.** It returns a copy kept in the
board's settings, which can still name the firmware the board had before. `AT+VER=?` and
`AT+BUILDTIME=?` report the firmware that is running.

## Limitations

- Uploads over SWD and debugging (`pio debug`) are not available for nRF52840 boards yet. On
  Apollo3 boards they need a J-Link.
- Uploads over SWD, the bootloader target and debugging have been tested with a RAKDAP1
  (`cmsis-dap`) on a RAK3172 only: `stlink`, `jlink` and Apollo3 boards are not tested yet.
- FUOTA (`SUPPORT_FUOTA`) is not available with the RUI3 4.x BSPs: their FUOTA sources predate the
  LoRaMac version they ship with.
- On Apollo3 boards, the package for Bluetooth OTA updates that the Arduino IDE also writes is not
  built.
- Uploads have not been tested on a Mac yet (see [Windows and macOS](#windows-and-macos)).
- On Windows, PlatformIO's folder needs a path with only ASCII letters: the compiler cannot open
  the BSP's files below a user name with accents (see [Troubleshooting](#troubleshooting)). Your
  projects can have accented letters in their path.
- Code that uses `__FILE__` (as `assert()` does) puts its file's path into the firmware.
  PlatformIO names the project's `.cpp` and `.c` files, its `lib/` folder and the libraries it
  downloads relative to the project, so that firmware does not depend on where the project is.
  A sketch's `.ino` files and libraries outside the project folder are named by their full path,
  so firmware that uses `__FILE__` in them differs from one folder or machine to another.

## Development

The repository holds the whole platform; it does not fork RAK's BSP repositories.

| Path | Contents |
|---|---|
| `platform.json`, `platform.py` | Platform definition; picks the BSP package for the board's MCU family |
| `builder/` | Build scripts: `main.py` (toolchain, images, upload), `frameworks/rui3.py` (the RUI3 build), `rui3_recipe.py` (reads the BSP's Arduino recipes), the three uploaders, `nrf52_full.py` (the merged nRF52 image), `swd.py` (probe uploads) |
| `misc/svd/` | The MCUs' register descriptions for the debugger |
| `boards/` | Board manifests, generated by `tools/boards.py` |
| `tools/` | `bsp.py` (repackages BSP releases, fetches and compares them), `bsp_patches.py` (their compatibility fixes), `boards.py` (board manifests and this README's tables), `parity.py` (compares a build with arduino-cli's), `hwtest.py` (hardware sessions) |
| `tests/` | Unit tests, including the uploaders against simulated boards |
| `examples/` | Example projects |
| `.github/` | CI and release workflows, and the scripts they run |

The maintainer tools (`tools/bsp.py`, `tools/boards.py`, `tools/parity.py`) run on Linux and macOS;
packaging is not supported on Windows.

Each RUI3 release of RAK's BSP repositories ([RAK-STM32-RUI](https://github.com/RAKWireless/RAK-STM32-RUI),
[RAK-nRF52-RUI](https://github.com/RAKWireless/RAK-nRF52-RUI),
[RAK-APOLLO3-RUI](https://github.com/RAKWireless/RAK-APOLLO3-RUI)) is repackaged once into
framework tarballs, which this repository publishes as release assets:

```bash
python tools/bsp.py package --tag v4.3.0_400                             # into dist/
python tools/bsp.py pin --tag v4.3.0_400 --platform-version 4.3.0        # platform.json
python tools/boards.py --tag v4.3.0_400                                  # boards/, platform.json, README.md
python tools/boards.py --tag v4.3.0_400 --check                          # fails if any is out of date
```

`bsp.py package` downloads the tag from GitHub, and `boards.py` reads the tarballs in `dist/`. With
`--git-root <folder>` both read the tag from local clones of the three BSP repositories instead,
kept side by side in that folder under their GitHub names (`RAK-STM32-RUI/`, `RAK-nRF52-RUI/`,
`RAK-APOLLO3-RUI/`). In those clones, read a release with `git show <tag>:<path>`: their
checked-out `main` branch is not where releases are made.

Published BSP files never change. A packaging fix for a tag that already has a release is a new
packaging revision of all three tarballs: `--revision 2` gives release `bsp-v4.3.0_400-2` and
package version `4.3.0+400.2`. More `bsp.py` commands:

```bash
python tools/bsp.py pinned                                    # the upstream tag platform.json pins
python tools/bsp.py fetch --pinned --out published            # the published tarballs, checksums checked
python tools/bsp.py compare published dist --tag v4.3.0_400   # same files inside? (exit 1 if not)
python tools/bsp.py notes --tag v4.3.0_400                    # release notes for the tarballs in dist/
python tools/bsp.py upstream                                  # RAK tags newer than the pinned one
python tools/boards.py --pinned --check                       # board files against the pinned BSP
```

`compare` checks every file inside the tarballs rather than the `.tar.gz` bytes, which depend on
the zlib build that compressed them.

With `SOURCE_DATE_EPOCH` set (seconds since 1970), the firmware's build date and time are that
moment in UTC instead of the local time, so the same sources and toolchain give byte-identical
images.

A platform used from a local copy takes the tarballs from `dist/` when they are there, so it builds
before anything is published. The `RUI3_BSP_DIST` environment variable (a folder or a base URL)
overrides both `dist/` and the release URLs.

`tools/hwtest.py` runs a hardware session on one machine, on Windows, macOS or Linux. It installs
PlatformIO Core and the platform as a user would, builds the examples, and with `--flash` uploads
to every connected board. It reads the build time each upload build stamped into the firmware,
and checks that the board then reports it (`AT+BUILDTIME=?`). The builds get a fresh
`SOURCE_DATE_EPOCH`, which `v4.3.0` ignores; the report says which time was stamped. It writes a
Markdown report:

```bash
python tools/hwtest.py session --ref v4.3.2           # install, build, find the boards
python tools/hwtest.py session --ref v4.3.2 --flash   # ...and upload to each and check it
python tools/hwtest.py bootcheck --board rak4631      # serial ports before and after at+boot
```

Tests (the upload tests need pyserial, so use PlatformIO's Python):

```bash
~/.platformio/penv/bin/python -m unittest discover -s tests
```

They include a snapshot of every board's compiler and linker settings, each menu option included,
as the platform reads them from the pinned BSP (in `dist/`, or installed). A BSP update or a change
to the recipe reader shows up as a difference there; when it is intended, rewrite the snapshots
and review their diff:

```bash
RUI3_UPDATE_SNAPSHOT=1 python -m unittest tests.test_rui3_snapshot
```

`tools/parity.py` builds a sketch twice, from the same BSP package and compiler: with arduino-cli,
the Arduino IDE's build engine, running RAK's own recipes, and with this platform. It compares the
compile commands, the link and the firmware images, and writes a `report.md` per board. Run it
after a BSP update. The first run downloads arduino-cli and its tools into the cache folder:

```bash
python tools/parity.py --board rak3172 --board rak4631 --board rak11720 --out parity --cache ~/.cache/rui3-parity
```

It exits with 0 when the builds match, apart from the differences the report lists as accepted,
1 when a difference remains, and 2 when it cannot compare them.

The two firmware images have the same code, but not the same layout. This platform compiles every
source as the Arduino IDE does, but links the objects in another order, as PlatformIO does, so
functions and data sit at other addresses. The tool shows the code is the same: arduino-cli's
objects, linked the way this platform links, give this platform's image byte for byte, and both
images define the same functions and data and run the same constructors in the same order.

CI runs on every push to `master` and every pull request: the unit tests, the generated-file
check and the example builds on Linux, Windows, an Intel Mac and an Apple Silicon Mac, plus a
comparison of the images the four build. Pull requests that change the BSP packaging also build
against freshly repackaged tarballs. Releases are prepared by workflows as drafts, and published
by the maintainer.

## License

The platform is licensed under the [Apache License 2.0](LICENSE).

The framework packages are RAKwireless's RUI3 BSPs, Copyright Shenzhen RAKwireless Technology
Co., Ltd., under RAKwireless's own license: BSD-style, with the condition that the software is used
only with RAKwireless products. Each package carries it as `LICENSE.txt`, as do the BSP
repositories.
