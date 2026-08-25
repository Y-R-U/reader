package com.airon.abreader;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.media.session.MediaSession;
import android.os.Build;
import android.os.IBinder;

/** Foreground service whose only job is to keep the WebView's audio
 *  playback alive when the screen is off or the app is backgrounded.
 *  On modern Android (esp. Samsung OEM builds), a partial wake lock alone
 *  is not enough — the OS may throttle/kill backgrounded audio unless the
 *  app is a foreground service with type mediaPlayback. */
public class PlaybackService extends Service {
    private static final String CHANNEL_ID = "abreader-playback";
    private static final int NOTIFICATION_ID = 1;

    public static final String EXTRA_SESSION_TOKEN = "session_token";
    public static final String EXTRA_TITLE = "title";
    public static final String EXTRA_ARTIST = "artist";

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onCreate() {
        super.onCreate();
        ensureChannel();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        MediaSession.Token token = intent == null
            ? null
            : intent.getParcelableExtra(EXTRA_SESSION_TOKEN);
        String title = intent == null ? null : intent.getStringExtra(EXTRA_TITLE);
        String artist = intent == null ? null : intent.getStringExtra(EXTRA_ARTIST);

        Notification notification = buildNotification(token, title, artist);

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
            );
        } else {
            startForeground(NOTIFICATION_ID, notification);
        }
        return START_NOT_STICKY;
    }

    private void ensureChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm == null || nm.getNotificationChannel(CHANNEL_ID) != null) return;
        NotificationChannel channel = new NotificationChannel(
            CHANNEL_ID,
            "Audiobook playback",
            NotificationManager.IMPORTANCE_LOW
        );
        channel.setShowBadge(false);
        channel.setSound(null, null);
        nm.createNotificationChannel(channel);
    }

    private Notification buildNotification(
        MediaSession.Token token,
        String title,
        String artist
    ) {
        Intent open = new Intent(this, MainActivity.class);
        open.setAction(Intent.ACTION_MAIN);
        open.addCategory(Intent.CATEGORY_LAUNCHER);
        open.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent contentIntent = PendingIntent.getActivity(
            this,
            0,
            open,
            PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );

        Notification.Builder builder = new Notification.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher)
            .setContentTitle(title != null && !title.isEmpty() ? title : "Audiobook")
            .setContentText(artist != null && !artist.isEmpty() ? artist : "Reader")
            .setContentIntent(contentIntent)
            .setOngoing(true)
            .setShowWhen(false)
            .setVisibility(Notification.VISIBILITY_PUBLIC);

        if (token != null) {
            builder.setStyle(new Notification.MediaStyle().setMediaSession(token));
        }
        return builder.build();
    }
}
