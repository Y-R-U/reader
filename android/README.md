# ABReader

ABReader is an Android APK wrapper for the local Airon Reader service.

The APK bundles the Reader HTML/CSS/JS client so the app opens away from the LAN.
When the phone is on the LAN, the client talks to the conversion backend at:

```text
http://192.168.0.236:7865
```

Synced audiobooks are stored in the WebView's IndexedDB and can be played when
the server is unreachable.

## Build

The toolchain is installed on this Mac via Homebrew:

- **JDK:** `/opt/homebrew/opt/openjdk` (currently OpenJDK 25). Plain `java`
  isn't on `PATH` by default — set `JAVA_HOME` before invoking gradle.
- **Android SDK:** `/opt/homebrew/share/android-commandlinetools` — recorded
  in `local.properties` (`sdk.dir=...`). `compileSdk 35`.
- **Gradle:** 9.4.1 at `/opt/homebrew/bin/gradle`. There is no `gradlew`
  wrapper in this project — use the system gradle directly.

Build the debug APK:

```bash
export JAVA_HOME="/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home"
export PATH="$JAVA_HOME/bin:$PATH"
cd /Users/aaronair/cc/abreader
gradle :app:assembleDebug
```

Output:

```text
app/build/outputs/apk/debug/app-debug.apk
```

### Releasing a new version

1. Update the bundled Reader assets (the WebView serves these offline):

   ```bash
   rsync -a --delete --exclude=downloads \
     ~/cc/yru/site/app/reader/ \
     ~/cc/abreader/app/src/main/assets/reader/
   ```

2. Bump `versionCode` + `versionName` in `app/build.gradle`.
3. Update the install hint in `~/cc/yru/site/app/reader/index.html` (the
   Settings modal has `<a href="downloads/abreader.apk?v=N">…v N</a>` —
   bump both the `?v=N` cache buster and the visible "v N" label).
4. Build (command above), then publish to the download path served by
   tts-server's static mount:

   ```bash
   cp app/build/outputs/apk/debug/app-debug.apk \
      ~/cc/yru/site/app/reader/downloads/abreader.apk
   ```

5. On the phone: open `http://192.168.0.236:7865/`, ⚙ Settings, tap the
   install link. Same versionCode is fine — Android will offer to update as
   long as the signature matches the previously-installed APK.

### Signature gotcha

Debug builds sign with the local `~/.android/debug.keystore`. APKs built on a
different machine won't replace this one without first uninstalling — and an
uninstall wipes the WebView's IndexedDB (cached audiobooks). Building from
this Mac avoids that.

### Verifying the produced APK

```bash
AAPT=$(ls /opt/homebrew/share/android-commandlinetools/build-tools/*/aapt | head -1)
"$AAPT" dump permissions app/build/outputs/apk/debug/app-debug.apk
"$AAPT" dump badging   app/build/outputs/apk/debug/app-debug.apk | grep -E 'package:|versionCode'
```

## Notes

- Cleartext HTTP is allowed only for `192.168.0.236`, `localhost`, and loopback.
- The WebView does not pause itself in `Activity.onPause()`, so audio is not
  deliberately stopped when the screen turns off.
- The bundled player calls an Android bridge on play/pause. The bridge holds a
  partial wake lock while audio is playing to improve screen-off playback.
- The Android wrapper mirrors playback into a native `MediaSession` so car and
  Bluetooth play/pause/previous/next controls can drive the web player. Previous
  and next map to 30-second skip steps for audiobooks.
- Android's noisy-audio-route broadcast pauses playback when the Bluetooth or
  headset route disconnects.
