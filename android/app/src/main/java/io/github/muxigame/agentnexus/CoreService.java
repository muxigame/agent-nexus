package io.github.muxigame.agentnexus;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;

import java.io.File;
import java.util.concurrent.TimeUnit;

/**
 * Keeps the core running as a foreground service (the notification is what lets Android keep it):
 * unpacks the runtime, starts {@code python -m agent_nexus.cli serve}, and starts it again when it
 * ends unexpectedly (at most 5 times in 10 minutes, like the desktop shell). {@link #ACTION_STOP}
 * (the notification's "停止", the keep-alive panel) is the owner stopping it: it asks the core to
 * shut down cleanly, stops the service and records the choice (KeepAlive.stoppedByOwner), so
 * nothing starts it again on its own.
 *
 * <p>Runs in its own process ({@code android:process=":core"}, {@code stopWithTask="false"}): the
 * console window's process can go with its recents card while this one stays. Recents clearing on
 * some phones (MIUI/HyperOS, ColorOS, ...) kills every process of the app anyway; then the service
 * comes back through START_STICKY, the restart alarms (one kept about a minute ahead while the core
 * runs, one set in {@link #onTaskRemoved}) or the watchdog job, as far as the system lets it (see
 * KeepAlive and docs/design.md §11.6).
 *
 * <p>The supervising thread and the core child belong to the {@code :core} process, not to one
 * service instance: when the system stops the service (not the owner), the core keeps running and
 * the next instance takes the same thread over instead of starting a second core.
 */
public final class CoreService extends Service {
    static final String ACTION_STOP = "io.github.muxigame.agentnexus.STOP";
    private static final String TAG = "AgentNexus";
    private static final String CHANNEL = "core";
    private static final int NOTIFICATION = 1;
    private static final long WINDOW_MS = 10 * 60 * 1000;
    private static final int RESTART_LIMIT = 5;
    /** How soon the restart alarm fires after the card was removed or the service was destroyed. */
    private static final long RESTART_DELAY_MS = 5000;
    /** The state file is rewritten at least this often while the status is unchanged. */
    private static final long HEARTBEAT_MS = 60 * 1000;

    /** Whether a service instance exists in this process ({@code :core}). */
    static volatile boolean running;
    /**
     * Whether that instance is a foreground service (startForeground succeeded). The restart alarm
     * and the watchdog start the service again unless this is true, so a service that Android 12+
     * let run only in the background gets another chance to become a foreground service.
     */
    static volatile boolean foreground;

    // Per process, shared by successive service instances (see the class comment).
    /** The owner stopped the service: the supervisor ends and does not start the core again. */
    private static volatile boolean stopping;
    /** Bumped for every new supervisor; an older one that sees a different value ends. */
    private static volatile int generation;
    private static Thread worker;
    private static volatile Process core;
    private static String status = "";
    private static long statusWritten;

    private boolean firstStart;
    private PowerManager.WakeLock wakeLock;

    /** The owner starts the service (the console window, "启动"): clears an earlier owner stop. */
    static boolean start(Context context) {
        KeepAlive.setStoppedByOwner(context, false);
        return startIfWanted(context, "app");
    }

    /**
     * Starts the service unless the owner stopped it. {@code by} names who asked (boot, update,
     * alarm, watchdog, app), for the kill record. From the background, Android 12+ refuses a
     * foreground service start unless the app is exempt (battery optimization off, an exact alarm,
     * boot); then this returns false and the next way back tries again.
     */
    static boolean startIfWanted(Context context, String by) {
        if (KeepAlive.stoppedByOwner(context)) return false;
        Intent intent = new Intent(context, CoreService.class).putExtra(KeepAlive.EXTRA_BY, by);
        try {
            if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent); else context.startService(intent);
            return true;
        } catch (IllegalStateException | SecurityException e) {  // ForegroundServiceStartNotAllowedException is an IllegalStateException
            Log.w(TAG, "keepalive: cannot start the service now (" + by + ")", e);
            return false;
        }
    }

    /** The owner stops the service (from the console window). */
    static void stop(Context context) {
        KeepAlive.setStoppedByOwner(context, true);
        try {
            context.startService(new Intent(context, CoreService.class).setAction(ACTION_STOP));
        } catch (IllegalStateException e) {  // not running and the caller is in the background: nothing to stop
            Log.w(TAG, "stop", e);
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        running = true;
        firstStart = true;
        KeepAlive.serviceCreated(this);
        synchronized (CoreService.class) {  // the supervisor's next status is written, not skipped as unchanged
            status = "";
            statusWritten = 0;
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            KeepAlive.setStoppedByOwner(this, true);
            stopping = true;
            setStatus(this, "正在停止…");
            new Thread(this::shutdown, "anx-stop").start();
            return START_NOT_STICKY;
        }
        if (KeepAlive.stoppedByOwner(this)) {  // e.g. a sticky restart after the owner stopped it
            // A start through startForegroundService() must still reach startForeground() first.
            startInForeground();
            stopForeground(true);
            stopSelf();
            return START_NOT_STICKY;
        }
        if (firstStart) {
            firstStart = false;
            String by = intent == null ? "system" : intent.getStringExtra(KeepAlive.EXTRA_BY);
            KeepAlive.noteRestoredBy(this, by == null ? "app" : by);
        }
        startInForeground();
        KeepAlive.scheduleWatchdog(this);
        synchronized (CoreService.class) {
            // An owner stop interrupts the old supervisor, which may not have ended yet: start a new one.
            if (worker == null || !worker.isAlive() || stopping) {
                stopping = false;
                int mine = ++generation;
                Context app = getApplicationContext();
                worker = new Thread(() -> supervise(app, mine), "anx-core");
                worker.start();
            }
        }
        return START_STICKY;
    }

    /**
     * The owner removed the app's card from recents (or cleared them). This process is separate and
     * the service does not stop with the task; in case the system kills this process too, an alarm
     * starts the service again a few seconds later (it does nothing if the service is still up).
     */
    @Override
    public void onTaskRemoved(Intent rootIntent) {
        if (!KeepAlive.stoppedByOwner(this)) KeepAlive.scheduleRestart(this, RESTART_DELAY_MS);
        super.onTaskRemoved(rootIntent);
    }

    private void startInForeground() {
        NotificationManager manager = getSystemService(NotificationManager.class);
        if (Build.VERSION.SDK_INT >= 26) {
            manager.createNotificationChannel(new NotificationChannel(CHANNEL, "Agent Nexus", NotificationManager.IMPORTANCE_LOW));
        }
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        PendingIntent keepAlive = PendingIntent.getActivity(this, 2,
                new Intent(this, MainActivity.class).setAction(MainActivity.ACTION_KEEPALIVE),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        PendingIntent stop = PendingIntent.getService(this, 3, new Intent(this, CoreService.class).setAction(ACTION_STOP),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        Notification.Builder builder = Build.VERSION.SDK_INT >= 26 ? new Notification.Builder(this, CHANNEL) : new Notification.Builder(this);
        Notification notification = builder.setContentTitle("Agent Nexus")
                .setContentText("保持与网关的连接")
                .setSmallIcon(R.drawable.ic_launcher)
                .setContentIntent(open)
                .setOngoing(true)
                .addAction(new Notification.Action.Builder(null, "后台保活", keepAlive).build())
                .addAction(new Notification.Action.Builder(null, "停止", stop).build())
                .build();
        try {
            if (Build.VERSION.SDK_INT >= 34) {
                startForeground(NOTIFICATION, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
            } else {
                startForeground(NOTIFICATION, notification);
            }
            foreground = true;
        } catch (IllegalStateException | SecurityException e) {
            // Android 12+: a sticky restart from the background may not become a foreground service
            // (no battery optimization exemption). Run on as a background service; the system may
            // stop it soon. The retry alarm (and the watchdog) start it again, which reaches this
            // point again, because `foreground` stays false.
            foreground = false;
            Log.w(TAG, "keepalive: startForeground refused", e);
            KeepAlive.scheduleRestart(this, 60 * 1000);
        }
        if (wakeLock == null) {
            // A partial wake lock keeps the gateway link alive while the screen is off.
            wakeLock = ((PowerManager) getSystemService(POWER_SERVICE)).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "AgentNexus:core");
            wakeLock.setReferenceCounted(false);
            wakeLock.acquire();
        }
    }

    /**
     * The status line the console window shows (it runs in another process: KeepAlive's state file).
     * Only written while a service instance exists: after the system stopped the service, the
     * supervisor carries on but does not overwrite what onDestroy wrote.
     */
    private static synchronized void setStatus(Context context, String value) {
        if (!running) return;
        long now = System.currentTimeMillis();
        if (value.equals(status) && now - statusWritten < HEARTBEAT_MS) return;
        status = value;
        statusWritten = now;
        KeepAlive.writeState(context, value, true);
    }

    /** Runs on the supervisor thread with the application context (it can outlive a service instance). */
    private static void supervise(Context context, int mine) {
        long[] starts = new long[RESTART_LIMIT];
        int count = 0;
        while (!stopping && generation == mine) {
            try {
                KeepAlive.armWatch(context);  // the restart alarm a minute ahead, pushed on while we run
                if (Runtime.alive(context)) {  // a core from an earlier supervisor is still running
                    setStatus(context, "运行中");
                    notifyUpdate(context);
                    Thread.sleep(3000);
                    continue;
                }
                setStatus(context, "正在准备运行环境…");
                File runtime = Runtime.install(context);
                long now = System.currentTimeMillis();
                if (count >= RESTART_LIMIT && now - starts[count % RESTART_LIMIT] < WINDOW_MS) {
                    String gaveUp = "Agent Nexus 反复意外退出，已停止自动重启（见 .anx/logs/android.log）";
                    setStatus(context, gaveUp);
                    Log.e(TAG, gaveUp);
                    return;
                }
                starts[count % RESTART_LIMIT] = now;
                count++;
                setStatus(context, "正在启动核心…");
                notifyUpdate(context);  // the network report is there before the core's first update round
                Process process = Runtime.command(context, runtime).start();
                core = process;
                // Wait in short steps, not one blocking waitFor(): the core downloads updates while it
                // runs, and the "update downloaded" notification is posted from here between steps.
                while (!process.waitFor(3, TimeUnit.SECONDS)) {
                    KeepAlive.armWatch(context);
                    if (Runtime.alive(context)) setStatus(context, "运行中");
                    notifyUpdate(context);
                }
                int code = process.exitValue();
                synchronized (CoreService.class) {
                    if (core == process) core = null;
                }
                if (!stopping && generation == mine) {
                    setStatus(context, "核心已退出（" + code + "），正在重新启动…");
                    // The end of the core's output, for `adb logcat -s AgentNexus` (the app's files are private).
                    Log.w(TAG, "core exited with " + code + "\n" + MainActivity.tail(Runtime.log(context), 3000));
                    Thread.sleep(2000);
                }
            } catch (InterruptedException e) {
                return;
            } catch (Exception e) {
                setStatus(context, "启动失败：" + e);
                Log.e(TAG, "core start failed", e);
                try { Thread.sleep(10000); } catch (InterruptedException interrupted) { return; }
            }
        }
    }

    /**
     * Keeps the core's network report current and posts the "update downloaded" notification once
     * per downloaded version (Updates.pending). Called every few seconds while the core runs.
     */
    private static void notifyUpdate(Context context) {
        try {
            Updates.reportNetwork(context);
            Updates.notifyIfPending(context);
        } catch (RuntimeException e) {
            Log.w(TAG, "update notice", e);
        }
    }

    private void shutdown() {
        Runtime.request(this, "POST", "/api/manager/shutdown");
        Process child = core;
        if (child != null) {
            try {
                for (int i = 0; i < 50 && child.isAlive(); i++) Thread.sleep(200);
            } catch (InterruptedException ignored) {
            }
            if (child.isAlive()) child.destroyForcibly();
        }
        Thread supervisor;
        synchronized (CoreService.class) {
            supervisor = worker;
        }
        if (supervisor != null) supervisor.interrupt();
        KeepAlive.writeState(this, "已停止", false);
        stopForeground(true);
        stopSelf();
    }

    @Override
    public void onDestroy() {
        running = false;
        foreground = false;
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        if (KeepAlive.stoppedByOwner(this)) {
            stopping = true;
            KeepAlive.writeState(this, "已停止", false);
        } else {
            // Not the owner (the system stopped the service): an orderly end, so not counted as a
            // kill, but it should come back. The supervisor and the core keep running in this
            // process; the next instance takes them over (no second core racing for the port).
            KeepAlive.writeState(this, "服务被系统停止，正在重新启动…", false);
            KeepAlive.scheduleRestart(this, RESTART_DELAY_MS);
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) { return null; }
}
