# Reader

Reader is Aaron's local audiobook reader stack. It is a server-backed web app with an Android wrapper APK.

## Layout

```text
reader/
├── web/      Static Reader UI served by the laptop TTS service
├── android/  Android WebView APK project for ABReader
├── server/   FastAPI/Kokoro backend code
└── scripts/  Small operational helpers
```

## Runtime

The live service is `com.airon.tts-server` on port `7865`.

The intended production setup is:

- `TTS_PWA_DIR=/Users/aaronair/cc/reader/web`
- `TTS_DATA_DIR=/Users/aaronair/cc/airon/tts-server`
- `TTS_VENV_PY=/Users/aaronair/cc/airon/tts-server/.venv/bin/python`

That keeps the code in this repo while leaving existing generated audiobooks, library state, logs, the venv, and the local auth password outside git.

## Common Tasks

Text cleanup rules that remove source watermarks before conversion live in:

```text
server/text_cleanup.json
```

Pronunciation replacements live in:

```text
server/pronunciations.json
```

After changing files in `web/`, sync the bundled Android copy:

```bash
scripts/sync-web-to-android.sh
```

Restart the local Reader service:

```bash
scripts/restart-server.sh
```

Build the APK from `android/` with the existing Gradle setup. Generated APKs are ignored by this repo; publish or copy them deliberately when needed.
