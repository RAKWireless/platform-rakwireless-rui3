# SVD files

Register descriptions of each MCU for the debugger's peripheral view (`pio debug`, the PlatformIO IDE). A board manifest names its file in `debug.svd_path`, and PlatformIO looks for it in this folder. The files are copied unchanged from their makers, apart from line endings (CRLF, like every file in this repository), and keep their own license, stated inside each file.

| File | MCU | Source | License |
|---|---|---|---|
| `STM32WLE5_CM4.svd` | STM32WLE5 (RAK3172 family) | STMicroelectronics, version 1.6, from ST's STM32WL CAD resources; taken from the [modm-io/cmsis-svd-stm32](https://github.com/modm-io/cmsis-svd-stm32) archive, which only changes line endings and trailing whitespace | Apache-2.0 (header comment) |
| `apollo3.svd` | Apollo3 Blue (RAK11720 family) | Ambiq Micro, version 1.0, from AmbiqSuite's `pack/SVD` folder; taken from [sparkfun/AmbiqSuiteSDK](https://github.com/sparkfun/AmbiqSuiteSDK) | BSD-3-Clause (`licenseText`; the file also keeps ARM's BSD-3-Clause example header) |
