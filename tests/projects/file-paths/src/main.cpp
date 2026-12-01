// Prints the paths of two sources, from __FILE__: this file's and that of
// the library in lib/probe. PlatformIO names both relative to the project
// folder, so every OS should build the same image. A .ino file would not do:
// PlatformIO names it by its full path, which differs between machines.

#include <Arduino.h>

#include "probe.h"

void setup()
{
    Serial.begin(115200);
}

void loop()
{
    Serial.println(__FILE__);
    Serial.println(probe_file());
    delay(1000);
}
