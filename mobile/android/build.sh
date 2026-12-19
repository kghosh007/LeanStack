#!/usr/bin/env bash
# Produce an unsigned APK using only the JDK and the Android SDK.
set -euo pipefail
cd "$(dirname "$0")"
sdk=${ANDROID_HOME:?Set ANDROID_HOME to the Android SDK}
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
out=${1:?Supply a new output directory}
mkdir -m 700 -- "$out"
mkdir "$out"/{classes,dex,generated}
"$tools/aapt2" compile --dir res -o "$out/resources.zip"
"$tools/aapt2" link -I "$platform" --manifest AndroidManifest.xml --java "$out/generated" \
    -o "$out/resources.apk" "$out/resources.zip"
javac -encoding UTF-8 -source 8 -target 8 -Xlint:all,-options -Werror \
    -bootclasspath "$platform" -classpath "$tools/core-lambda-stubs.jar" \
    -d "$out/classes" "$out/generated/dev/leanstack/fleet/R.java" src/*.java
"$tools/d8" --lib "$platform" --min-api 31 --output "$out/dex" "$out"/classes/dev/leanstack/fleet/*.class
# Use a fixed ZIP timestamp so identical classes.dex files produce the same unsigned APK.
TZ=UTC jar --update --date=2000-01-01T00:00:00Z --file "$out/resources.apk" -C "$out/dex" classes.dex
"$tools/zipalign" -p 4 "$out/resources.apk" "$out/leanstack-unsigned.apk"
