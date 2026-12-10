package io.github.muxigame.agentnexus;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/**
 * The restart alarms (KeepAlive.scheduleRestart, KeepAlive.armWatch): start the service again
 * unless the owner stopped it or it is already a foreground service. Not exported: only this
 * app's own PendingIntents reach it. Runs in {@code :core}, so {@link CoreService#foreground}
 * describes the service of this process; a service that runs only in the background (Android
 * 12+ refused startForeground) is started again so that it can become a foreground service.
 */
public final class KeepAliveReceiver extends BroadcastReceiver {
    /** After a refused start, the next try (the watchdog also tries every 15 minutes). */
    private static final long RETRY_MS = 5 * 60 * 1000L;

    @Override
    public void onReceive(Context context, Intent intent) {
        if (!KeepAlive.ACTION_RESTART.equals(intent.getAction()) || CoreService.foreground) return;
        if (!CoreService.startIfWanted(context, "alarm")) KeepAlive.scheduleRestart(context, RETRY_MS);
    }
}
