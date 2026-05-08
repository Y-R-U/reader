# Codex Guide: Reader

This repo is the source-of-truth code backup for Aaron's Reader project.

## Layout

- `web/`: static Reader UI served by the laptop service.
- `android/`: ABReader Android WebView APK project.
- `server/`: FastAPI/Kokoro TTS backend code.
- `scripts/`: operational helpers.

## Working Rules

- Keep generated audiobook data, logs, venvs, local passwords, and APK build output out of git.
- The live service should serve `web/` via `TTS_PWA_DIR`.
- Runtime data should stay outside the repo via `TTS_DATA_DIR`.
- After changing `web/`, run `scripts/sync-web-to-android.sh` before rebuilding the APK.
- Do not edit or commit `.reader_password`, `jobs/`, `library.json`, or Gradle build outputs.
- Restart `com.airon.tts-server` after backend or served-web changes when the user wants the live service updated.
