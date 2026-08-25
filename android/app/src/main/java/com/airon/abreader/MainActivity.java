package com.airon.abreader;

import android.annotation.SuppressLint;
import android.Manifest;
import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.media.AudioManager;
import android.media.MediaMetadata;
import android.media.MediaRecorder;
import android.media.session.MediaSession;
import android.media.session.PlaybackState;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.PowerManager;
import android.provider.MediaStore;
import android.util.Base64;
import android.view.KeyEvent;
import android.webkit.ValueCallback;
import android.webkit.MimeTypeMap;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.webkit.JavascriptInterface;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;

public class MainActivity extends Activity {
    private static final String APP_ORIGIN = "https://abreader.local";
    private static final String ENTRY_URL = APP_ORIGIN + "/index.html";
    private static final int FILE_CHOOSER_REQUEST = 42;
    private static final int RECORD_AUDIO_REQUEST = 8;

    private WebView webView;
    private PowerManager.WakeLock playbackWakeLock;
    private ValueCallback<Uri[]> fileChooserCallback;
    private PermissionRequest pendingPermissionRequest;
    private MediaSession mediaSession;
    private boolean hasMedia = false;
    private boolean noisyReceiverRegistered = false;
    private boolean playing = false;
    private String mediaTitle = "Audiobook";
    private String mediaArtist = "Reader";
    private long mediaDurationMs = 0;
    private long mediaPositionMs = 0;
    private float mediaPlaybackRate = 1.0f;
    private final Map<String, PendingDownload> pendingDownloads = new ConcurrentHashMap<>();
    private final Object recorderLock = new Object();
    private MediaRecorder activeRecorder;
    private File activeRecorderFile;

    private final BroadcastReceiver noisyReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            if (AudioManager.ACTION_AUDIO_BECOMING_NOISY.equals(intent.getAction())) {
                dispatchPause();
            }
        }
    };

    @SuppressLint({"SetJavaScriptEnabled", "WakelockTimeout"})
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        PowerManager powerManager = (PowerManager) getSystemService(POWER_SERVICE);
        playbackWakeLock = powerManager.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "ABReader:Playback");
        setupMediaSession();

        webView = new WebView(this);
        setContentView(webView);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);

        webView.addJavascriptInterface(new AudioBridge(), "ABReaderAndroid");
        webView.setWebChromeClient(new ReaderChromeClient());
        webView.setWebViewClient(new AssetClient());
        webView.loadUrl(ENTRY_URL);
        requestLegacyDownloadPermission();
    }

    @Override
    protected void onDestroy() {
        cleanupActiveRecorder();
        unregisterNoisyReceiver();
        stopPlaybackService();
        if (mediaSession != null) {
            mediaSession.setActive(false);
            mediaSession.release();
            mediaSession = null;
        }
        if (playbackWakeLock != null && playbackWakeLock.isHeld()) {
            playbackWakeLock.release();
        }
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }

    @Override
    public void onBackPressed() {
        if (webView != null) {
            webView.evaluateJavascript(
                "(window.ABReaderHandleBack && window.ABReaderHandleBack()) ? '1' : '0';",
                handled -> {
                    if (!"\"1\"".equals(handled)) MainActivity.super.onBackPressed();
                }
            );
            return;
        }
        super.onBackPressed();
    }

    public class AudioBridge {
        @JavascriptInterface
        public void playbackState(String state) {
            runOnUiThread(() -> setPlaybackState("playing".equals(state)));
        }

        @JavascriptInterface
        public void mediaMetadata(String title, String artist, double durationSeconds) {
            runOnUiThread(() -> {
                hasMedia = true;
                mediaTitle = cleanMediaString(title, "Audiobook");
                mediaArtist = cleanMediaString(artist, "Reader");
                mediaDurationMs = secondsToMillis(durationSeconds);
                updateMediaMetadata();
                if (mediaSession != null) mediaSession.setActive(true);
                updateMediaPlaybackState();
                if (playing) startPlaybackService();
            });
        }

        @JavascriptInterface
        public void mediaPosition(double positionSeconds, double durationSeconds, double playbackRate) {
            runOnUiThread(() -> {
                mediaPositionMs = secondsToMillis(positionSeconds);
                mediaDurationMs = secondsToMillis(durationSeconds);
                mediaPlaybackRate = playbackRate > 0 ? (float) playbackRate : 1.0f;
                updateMediaPlaybackState();
            });
        }

        @JavascriptInterface
        public String beginFileDownload(String fileName, String mimeType) {
            try {
                String id = UUID.randomUUID().toString();
                File tmp = File.createTempFile("abreader-" + id, ".download", getCacheDir());
                pendingDownloads.put(id, new PendingDownload(
                    tmp,
                    cleanDownloadName(fileName),
                    cleanMediaString(mimeType, "audio/mpeg")
                ));
                return id;
            } catch (Exception e) {
                return "";
            }
        }

        @JavascriptInterface
        public boolean writeFileDownloadChunk(String id, String base64Chunk) {
            PendingDownload download = pendingDownloads.get(id);
            if (download == null || base64Chunk == null) return false;
            try (FileOutputStream out = new FileOutputStream(download.tmpFile, true)) {
                out.write(Base64.decode(base64Chunk, Base64.DEFAULT));
                return true;
            } catch (Exception e) {
                return false;
            }
        }

        @JavascriptInterface
        public String finishFileDownload(String id) {
            PendingDownload download = pendingDownloads.remove(id);
            if (download == null) return "";
            try {
                savePendingDownload(download);
                return download.fileName;
            } catch (Exception e) {
                return "";
            } finally {
                //noinspection ResultOfMethodCallIgnored
                download.tmpFile.delete();
            }
        }

        @JavascriptInterface
        public void cancelFileDownload(String id) {
            PendingDownload download = pendingDownloads.remove(id);
            if (download != null) {
                //noinspection ResultOfMethodCallIgnored
                download.tmpFile.delete();
            }
        }

        /** Voice notes — native MediaRecorder path. The WebView's getUserMedia
         *  rejects mic acquisition with NotReadableError on some Android
         *  builds (e.g. Samsung A16 with passive Hey-Google listening) even
         *  with RECORD_AUDIO granted. Native MediaRecorder uses the same
         *  pipeline as the system Voice Recorder, which we've confirmed
         *  works on this device, so it bypasses the broken layer entirely.
         *  Returns true on successful start, false on any failure. */
        @JavascriptInterface
        public boolean startNativeRecording() {
            synchronized (recorderLock) {
                if (activeRecorder != null) return false;
                File outFile;
                try {
                    outFile = File.createTempFile("note-", ".m4a", getCacheDir());
                } catch (IOException e) {
                    return false;
                }
                MediaRecorder rec;
                try {
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                        rec = new MediaRecorder(MainActivity.this);
                    } else {
                        rec = new MediaRecorder();
                    }
                } catch (Exception e) {
                    //noinspection ResultOfMethodCallIgnored
                    outFile.delete();
                    return false;
                }
                try {
                    rec.setAudioSource(MediaRecorder.AudioSource.MIC);
                    rec.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4);
                    rec.setAudioEncoder(MediaRecorder.AudioEncoder.AAC);
                    rec.setAudioEncodingBitRate(96000);
                    rec.setAudioSamplingRate(44100);
                    rec.setAudioChannels(1);
                    rec.setOutputFile(outFile.getAbsolutePath());
                    rec.prepare();
                    rec.start();
                } catch (Exception e) {
                    try { rec.release(); } catch (Exception ignored) {}
                    //noinspection ResultOfMethodCallIgnored
                    outFile.delete();
                    return false;
                }
                activeRecorder = rec;
                activeRecorderFile = outFile;
                return true;
            }
        }

        /** Stop the active recording and return the AAC/MP4 audio as a base64
         *  string. Empty string on failure. */
        @JavascriptInterface
        public String stopNativeRecording() {
            MediaRecorder capturedRecorder;
            File capturedFile;
            synchronized (recorderLock) {
                capturedRecorder = activeRecorder;
                capturedFile = activeRecorderFile;
                activeRecorder = null;
                activeRecorderFile = null;
            }
            if (capturedRecorder == null || capturedFile == null) return "";
            try {
                try { capturedRecorder.stop(); } catch (Exception ignored) {
                    // stop() throws if the recording was very short — file
                    // may still have valid data, so we continue.
                }
                try { capturedRecorder.release(); } catch (Exception ignored) {}
                if (!capturedFile.exists() || capturedFile.length() == 0) return "";
                byte[] data = readAllBytes(capturedFile);
                return Base64.encodeToString(data, Base64.NO_WRAP);
            } catch (Exception e) {
                return "";
            } finally {
                //noinspection ResultOfMethodCallIgnored
                capturedFile.delete();
            }
        }

        @JavascriptInterface
        public void cancelNativeRecording() {
            cleanupActiveRecorder();
        }

        @JavascriptInterface
        public boolean nativeRecordingAvailable() {
            return true;
        }
    }

    private void cleanupActiveRecorder() {
        MediaRecorder capturedRecorder;
        File capturedFile;
        synchronized (recorderLock) {
            capturedRecorder = activeRecorder;
            capturedFile = activeRecorderFile;
            activeRecorder = null;
            activeRecorderFile = null;
        }
        if (capturedRecorder != null) {
            try { capturedRecorder.stop(); } catch (Exception ignored) {}
            try { capturedRecorder.release(); } catch (Exception ignored) {}
        }
        if (capturedFile != null) {
            //noinspection ResultOfMethodCallIgnored
            capturedFile.delete();
        }
    }

    private static byte[] readAllBytes(File f) throws IOException {
        long len = f.length();
        if (len > 50L * 1024 * 1024) throw new IOException("recording too large");
        byte[] buf = new byte[(int) len];
        try (FileInputStream in = new FileInputStream(f)) {
            int total = 0;
            while (total < buf.length) {
                int n = in.read(buf, total, buf.length - total);
                if (n <= 0) break;
                total += n;
            }
            if (total < buf.length) {
                byte[] trimmed = new byte[total];
                System.arraycopy(buf, 0, trimmed, 0, total);
                return trimmed;
            }
        }
        return buf;
    }

    private void setupMediaSession() {
        mediaSession = new MediaSession(this, "ABReader");
        mediaSession.setFlags(
            MediaSession.FLAG_HANDLES_MEDIA_BUTTONS
                | MediaSession.FLAG_HANDLES_TRANSPORT_CONTROLS
        );
        mediaSession.setCallback(new MediaSession.Callback() {
            @Override
            public void onPlay() {
                dispatchPlay();
            }

            @Override
            public void onPause() {
                dispatchPause();
            }

            @Override
            public void onStop() {
                dispatchPause();
            }

            @Override
            public void onSkipToNext() {
                dispatchSkip(30);
            }

            @Override
            public void onSkipToPrevious() {
                dispatchSkip(-30);
            }

            @Override
            public void onFastForward() {
                dispatchSkip(30);
            }

            @Override
            public void onRewind() {
                dispatchSkip(-30);
            }

            @Override
            public void onSeekTo(long pos) {
                dispatchSeekTo(pos / 1000.0);
            }

            @Override
            public boolean onMediaButtonEvent(Intent mediaButtonIntent) {
                KeyEvent event = mediaButtonIntent.getParcelableExtra(Intent.EXTRA_KEY_EVENT);
                if (event == null || event.getAction() != KeyEvent.ACTION_DOWN) {
                    return true;
                }
                switch (event.getKeyCode()) {
                    case KeyEvent.KEYCODE_MEDIA_PLAY:
                        dispatchPlay();
                        return true;
                    case KeyEvent.KEYCODE_MEDIA_PAUSE:
                    case KeyEvent.KEYCODE_MEDIA_STOP:
                        dispatchPause();
                        return true;
                    case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE:
                    case KeyEvent.KEYCODE_HEADSETHOOK:
                        dispatchToggle();
                        return true;
                    case KeyEvent.KEYCODE_MEDIA_NEXT:
                        dispatchSkip(30);
                        return true;
                    case KeyEvent.KEYCODE_MEDIA_PREVIOUS:
                        dispatchSkip(-30);
                        return true;
                    case KeyEvent.KEYCODE_MEDIA_FAST_FORWARD:
                        dispatchSkip(30);
                        return true;
                    case KeyEvent.KEYCODE_MEDIA_REWIND:
                        dispatchSkip(-30);
                        return true;
                    default:
                        return super.onMediaButtonEvent(mediaButtonIntent);
                }
            }
        });
        updateMediaMetadata();
        updateMediaPlaybackState();
    }

    private void setPlaybackState(boolean isPlaying) {
        playing = isPlaying;
        if (playing) {
            registerNoisyReceiver();
            if (!playbackWakeLock.isHeld()) playbackWakeLock.acquire();
            if (mediaSession != null) mediaSession.setActive(true);
            startPlaybackService();
        } else {
            unregisterNoisyReceiver();
            if (playbackWakeLock.isHeld()) playbackWakeLock.release();
            if (mediaSession != null && hasMedia) mediaSession.setActive(true);
            stopPlaybackService();
        }
        updateMediaPlaybackState();
    }

    private void startPlaybackService() {
        if (mediaSession == null) return;
        Intent intent = new Intent(this, PlaybackService.class);
        intent.putExtra(PlaybackService.EXTRA_SESSION_TOKEN, mediaSession.getSessionToken());
        intent.putExtra(PlaybackService.EXTRA_TITLE, mediaTitle);
        intent.putExtra(PlaybackService.EXTRA_ARTIST, mediaArtist);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            startForegroundService(intent);
        } else {
            startService(intent);
        }
    }

    private void stopPlaybackService() {
        stopService(new Intent(this, PlaybackService.class));
    }

    private void updateMediaMetadata() {
        if (mediaSession == null) return;
        MediaMetadata.Builder builder = new MediaMetadata.Builder()
            .putString(MediaMetadata.METADATA_KEY_TITLE, mediaTitle)
            .putString(MediaMetadata.METADATA_KEY_ARTIST, mediaArtist)
            .putString(MediaMetadata.METADATA_KEY_ALBUM, mediaTitle);
        if (mediaDurationMs > 0) {
            builder.putLong(MediaMetadata.METADATA_KEY_DURATION, mediaDurationMs);
        }
        mediaSession.setMetadata(builder.build());
    }

    private void updateMediaPlaybackState() {
        if (mediaSession == null) return;
        long actions = PlaybackState.ACTION_PLAY
            | PlaybackState.ACTION_PAUSE
            | PlaybackState.ACTION_PLAY_PAUSE
            | PlaybackState.ACTION_STOP
            | PlaybackState.ACTION_SEEK_TO
            | PlaybackState.ACTION_SKIP_TO_NEXT
            | PlaybackState.ACTION_SKIP_TO_PREVIOUS
            | PlaybackState.ACTION_FAST_FORWARD
            | PlaybackState.ACTION_REWIND;
        int state = playing ? PlaybackState.STATE_PLAYING : PlaybackState.STATE_PAUSED;
        mediaSession.setPlaybackState(new PlaybackState.Builder()
            .setActions(actions)
            .setState(state, mediaPositionMs, mediaPlaybackRate)
            .build());
    }

    private void registerNoisyReceiver() {
        if (noisyReceiverRegistered) return;
        IntentFilter filter = new IntentFilter(AudioManager.ACTION_AUDIO_BECOMING_NOISY);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(noisyReceiver, filter, Context.RECEIVER_NOT_EXPORTED);
        } else {
            registerReceiver(noisyReceiver, filter);
        }
        noisyReceiverRegistered = true;
    }

    private void unregisterNoisyReceiver() {
        if (!noisyReceiverRegistered) return;
        unregisterReceiver(noisyReceiver);
        noisyReceiverRegistered = false;
    }

    private void dispatchPlay() {
        evaluatePlayerCommand("play()");
    }

    private void dispatchPause() {
        evaluatePlayerCommand("pause()");
    }

    private void dispatchToggle() {
        evaluatePlayerCommand("toggle()");
    }

    private void dispatchSkip(int seconds) {
        evaluatePlayerCommand(String.format(Locale.US, "skip(%d)", seconds));
    }

    private void dispatchSeekTo(double seconds) {
        evaluatePlayerCommand(String.format(Locale.US, "seekTo(%.3f)", seconds));
    }

    private void evaluatePlayerCommand(String command) {
        if (webView == null) return;
        runOnUiThread(() -> {
            if (webView != null) {
                webView.evaluateJavascript(
                    "(window.ABReaderNativeControls&&window.ABReaderNativeControls." + command + ");",
                    null
                );
            }
        });
    }

    private String cleanMediaString(String value, String fallback) {
        return value == null || value.trim().isEmpty() ? fallback : value;
    }

    private long secondsToMillis(double seconds) {
        if (!Double.isFinite(seconds) || seconds <= 0) return 0;
        return Math.max(0, (long) (seconds * 1000));
    }

    private String cleanDownloadName(String value) {
        String name = value == null ? "" : value.trim();
        if (name.isEmpty()) name = "audiobook.mp3";
        name = name.replaceAll("[\\\\/:*?\"<>|\\r\\n]+", "_");
        if (!name.toLowerCase(Locale.ROOT).endsWith(".mp3")) name += ".mp3";
        return name;
    }

    private void savePendingDownload(PendingDownload download) throws IOException {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            savePendingDownloadWithMediaStore(download);
        } else {
            savePendingDownloadLegacy(download);
        }
    }

    private void requestLegacyDownloadPermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) return;
        if (checkSelfPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE) == PackageManager.PERMISSION_GRANTED) return;
        requestPermissions(new String[] { Manifest.permission.WRITE_EXTERNAL_STORAGE }, 7);
    }

    private void savePendingDownloadWithMediaStore(PendingDownload download) throws IOException {
        ContentResolver resolver = getContentResolver();
        ContentValues values = new ContentValues();
        values.put(MediaStore.Downloads.DISPLAY_NAME, download.fileName);
        values.put(MediaStore.Downloads.MIME_TYPE, download.mimeType);
        values.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS);
        values.put(MediaStore.Downloads.IS_PENDING, 1);
        Uri uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
        if (uri == null) throw new IOException("download insert failed");
        try (OutputStream out = resolver.openOutputStream(uri);
             FileInputStream in = new FileInputStream(download.tmpFile)) {
            if (out == null) throw new IOException("download output failed");
            copy(in, out);
        } catch (IOException e) {
            resolver.delete(uri, null, null);
            throw e;
        }
        values.clear();
        values.put(MediaStore.Downloads.IS_PENDING, 0);
        resolver.update(uri, values, null, null);
    }

    private void savePendingDownloadLegacy(PendingDownload download) throws IOException {
        File dir = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS);
        if (!dir.exists() && !dir.mkdirs()) throw new IOException("downloads unavailable");
        File outFile = uniqueFile(dir, download.fileName);
        try (FileInputStream in = new FileInputStream(download.tmpFile);
             FileOutputStream out = new FileOutputStream(outFile)) {
            copy(in, out);
        }
    }

    private File uniqueFile(File dir, String fileName) {
        File file = new File(dir, fileName);
        int dot = fileName.lastIndexOf('.');
        String base = dot > 0 ? fileName.substring(0, dot) : fileName;
        String ext = dot > 0 ? fileName.substring(dot) : "";
        int i = 2;
        while (file.exists()) {
            file = new File(dir, base + " " + i + ext);
            i++;
        }
        return file;
    }

    private void copy(InputStream in, OutputStream out) throws IOException {
        byte[] buffer = new byte[64 * 1024];
        int read;
        while ((read = in.read(buffer)) != -1) {
            out.write(buffer, 0, read);
        }
    }

    private static class PendingDownload {
        final File tmpFile;
        final String fileName;
        final String mimeType;

        PendingDownload(File tmpFile, String fileName, String mimeType) {
            this.tmpFile = tmpFile;
            this.fileName = fileName;
            this.mimeType = mimeType;
        }
    }

    private class ReaderChromeClient extends WebChromeClient {
        @Override
        public boolean onShowFileChooser(
            WebView webView,
            ValueCallback<Uri[]> filePathCallback,
            FileChooserParams fileChooserParams
        ) {
            if (fileChooserCallback != null) {
                fileChooserCallback.onReceiveValue(null);
            }
            fileChooserCallback = filePathCallback;

            Intent intent = fileChooserParams.createIntent();
            intent.addCategory(Intent.CATEGORY_OPENABLE);
            try {
                startActivityForResult(intent, FILE_CHOOSER_REQUEST);
            } catch (Exception e) {
                fileChooserCallback = null;
                return false;
            }
            return true;
        }

        @Override
        public void onPermissionRequest(final PermissionRequest request) {
            runOnUiThread(() -> handlePermissionRequest(request));
        }

        @Override
        public void onPermissionRequestCanceled(PermissionRequest request) {
            runOnUiThread(() -> {
                if (pendingPermissionRequest == request) {
                    pendingPermissionRequest = null;
                }
            });
        }
    }

    /** WebView is asking for hardware access (currently we only honour the
     *  microphone — for voice notes). Defers to the Android runtime
     *  permission flow when the OS hasn't granted RECORD_AUDIO yet. */
    private void handlePermissionRequest(PermissionRequest request) {
        boolean wantsAudio = false;
        for (String r : request.getResources()) {
            if (PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(r)) {
                wantsAudio = true;
                break;
            }
        }
        if (!wantsAudio) {
            request.deny();
            return;
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            request.grant(new String[] { PermissionRequest.RESOURCE_AUDIO_CAPTURE });
            return;
        }
        if (pendingPermissionRequest != null) {
            // A previous request is still in flight; deny this one to keep
            // the contract simple. The user can tap the mic button again.
            request.deny();
            return;
        }
        pendingPermissionRequest = request;
        requestPermissions(new String[] { Manifest.permission.RECORD_AUDIO }, RECORD_AUDIO_REQUEST);
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != RECORD_AUDIO_REQUEST) return;
        PermissionRequest pending = pendingPermissionRequest;
        pendingPermissionRequest = null;
        if (pending == null) return;
        boolean granted = grantResults.length > 0
            && grantResults[0] == PackageManager.PERMISSION_GRANTED;
        if (granted) {
            pending.grant(new String[] { PermissionRequest.RESOURCE_AUDIO_CAPTURE });
        } else {
            pending.deny();
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != FILE_CHOOSER_REQUEST || fileChooserCallback == null) return;
        Uri[] result = WebChromeClient.FileChooserParams.parseResult(resultCode, data);
        fileChooserCallback.onReceiveValue(result);
        fileChooserCallback = null;
    }

    private class AssetClient extends WebViewClient {
        @Override
        public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
            Uri uri = request.getUrl();
            if (!"abreader.local".equals(uri.getHost())) return null;
            if (!"GET".equalsIgnoreCase(request.getMethod())) return null;

            String path = uri.getPath();
            if (path == null || path.equals("/")) path = "/index.html";
            String assetPath = "reader" + path;

            try {
                InputStream stream = getAssets().open(assetPath);
                return new WebResourceResponse(mimeFor(path), "UTF-8", stream);
            } catch (IOException ignored) {
                return null;
            }
        }

        private String mimeFor(String path) {
            String lower = path.toLowerCase(Locale.ROOT);
            if (lower.endsWith(".js")) return "text/javascript";
            if (lower.endsWith(".css")) return "text/css";
            if (lower.endsWith(".html")) return "text/html";
            if (lower.endsWith(".json")) return "application/json";
            if (lower.endsWith(".svg")) return "image/svg+xml";
            String ext = MimeTypeMap.getFileExtensionFromUrl(path);
            String guessed = MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext);
            return guessed != null ? guessed : "application/octet-stream";
        }
    }
}
