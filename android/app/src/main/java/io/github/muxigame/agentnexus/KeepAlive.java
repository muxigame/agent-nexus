package io.github.muxigame.agentnexus;

import android.app.AlarmManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.os.PowerManager;
import android.os.Process;
import android.os.SystemClock;
import android.util.Log;

import org.json.JSONObject;

import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

/**
 * Keeping the core running when the phone clears recent apps (docs/design.md §11.6).
 *
 * <p>The service and the core run in their own process ({@code :core}), so the console window
 * (WebView, main process) can go with its task while the core stays. State that both processes
 * read lives in small files under {@code files/keepalive/} (SharedPreferences are not safe across
 * processes):
 * <ul>
 *   <li>{@code stopped}: the owner stopped the service (notification "停止" or the keep-alive
 *       panel). While it exists nothing restarts the service on its own: not the alarm, not the
 *       watchdog job, not boot, not an update. Opening the app does not start it either; the
 *       owner starts it again with "启动".</li>
 *   <li>{@code service.json}: what the service is doing ({@code status}, shown by the console
 *       window), the {@code :core} process id, the boot and the installed package it belongs to,
 *       and {@code running}. A new {@code :core} process that finds {@code running} from another
 *       process of the same boot and the same install, with no owner stop in between, knows the
 *       previous one was killed: it records that in {@code killed.json}.</li>
 *   <li>{@code killed.json} / {@code seen}: the last unexpected kill, and the last one the owner
 *       has seen in the keep-alive panel (the panel opens by itself for a newer one).</li>
 *   <li>{@code battery-asked}: the battery optimization request was shown once.</li>
 * </ul>
 * Ways back after a kill, all legitimate and all skipped after an owner stop: START_STICKY (the
 * system restarts the service), a restart alarm kept about a minute ahead while the core runs and
 * pushed on every 30 seconds ({@link #armWatch}: it is already set when a recents clean kills the
 * process before any callback runs, and never fires while the process lives), an alarm a few
 * seconds after the card was removed or the service was stopped ({@link #scheduleRestart}), and a
 * persisted JobScheduler job every 15 minutes ({@link #scheduleWatchdog}). Starting a foreground service from the background on Android 12+
 * is allowed for an app the owner exempted from battery optimization, which is why the app asks
 * for it; OEM systems (MIUI/HyperOS and others) also block background starts unless the owner
 * allows autostart.
 */
final class KeepAlive {
    static final String ACTION_RESTART = "io.github.muxigame.agentnexus.RESTART";
    static final String EXTRA_BY = "by";
    private static final String TAG = "AgentNexus";
    private static final int JOB_WATCHDOG = 1;
    private static final long WATCHDOG_MS = 15 * 60 * 1000L;
    /** Two boot-time estimates within this are the same boot. */
    private static final long SAME_BOOT_MS = 60 * 1000L;
    /** armWatch: the alarm is this far ahead, and pushed on when it is less than WATCH_REARM_MS ahead. */
    private static final long WATCH_MS = 60 * 1000L;
    private static final long WATCH_REARM_MS = 30 * 1000L;
    /** PendingIntent request codes: the one-shot restart and the alarm armWatch keeps ahead. */
    private static final int ALARM_RESTART = 0;
    private static final int ALARM_WATCH = 1;
    /** Serializes writes of service.json within a process (other processes use their own temp names). */
    private static final Object STATE_LOCK = new Object();
    private static final java.util.concurrent.atomic.AtomicLong TEMP = new java.util.concurrent.atomic.AtomicLong();
    private static long watchArmedAt;

    private KeepAlive() {}

    private static File dir(Context context) {
        File dir = new File(context.getFilesDir(), "keepalive");
        //noinspection ResultOfMethodCallIgnored
        dir.mkdirs();
        return dir;
    }

    // ---- the owner's choice ---------------------------------------------------------------

    static boolean stoppedByOwner(Context context) { return new File(dir(context), "stopped").isFile(); }

    static void setStoppedByOwner(Context context, boolean stopped) {
        File flag = new File(dir(context), "stopped");
        try {
            if (stopped) {
                Files.write(flag.toPath(), Long.toString(System.currentTimeMillis()).getBytes(StandardCharsets.UTF_8));
            } else if (flag.exists() && !flag.delete()) {
                Log.w(TAG, "keepalive: cannot remove the stop flag");
            }
        } catch (Exception e) {
            Log.w(TAG, "keepalive: stop flag", e);
        }
        if (stopped) {
            cancelRestart(context);
            cancelWatchdog(context);
        }
    }

    // ---- service state shared with the console window -------------------------------------

    /** The status line for the console window (written by the service in {@code :core}). */
    static String status(Context context) {
        JSONObject state = read(new File(dir(context), "service.json"));
        if (stoppedByOwner(context)) return "已停止（点“启动”重新运行）";
        return state == null ? "正在启动…" : state.optString("status", "正在启动…");
    }

    /** Called once per {@code :core} process when the service is created. */
    static void serviceCreated(Context context) {
        File file = new File(dir(context), "service.json");
        JSONObject previous = read(file);
        long boot = bootTime();
        long installed = installedAt(context);
        if (previous != null && previous.optBoolean("running") && previous.optInt("pid") != Process.myPid()
                && Math.abs(previous.optLong("boot") - boot) < SAME_BOOT_MS
                && previous.optLong("installed") == installed && !stoppedByOwner(context)) {
            try {
                JSONObject old = read(new File(dir(context), "killed.json"));
                JSONObject killed = new JSONObject()
                        .put("at", System.currentTimeMillis())
                        .put("last_seen", previous.optLong("at"))
                        .put("count", (old == null ? 0 : old.optInt("count")) + 1);
                write(new File(dir(context), "killed.json"), killed);
                Log.w(TAG, "keepalive: the previous core process was killed (" + killed + ")");
            } catch (Exception e) {
                Log.w(TAG, "keepalive: kill record", e);
            }
        }
        writeState(context, "正在启动…", true);
    }

    /** {@code running}: the service is up in this process (false after an orderly stop). */
    static void writeState(Context context, String status, boolean running) {
        synchronized (STATE_LOCK) {
            writeStateLocked(context, status, running);
        }
    }

    private static void writeStateLocked(Context context, String status, boolean running) {
        try {
            JSONObject state = new JSONObject()
                    .put("status", status)
                    .put("running", running)
                    .put("pid", Process.myPid())
                    .put("boot", bootTime())
                    .put("installed", installedAt(context))
                    .put("at", System.currentTimeMillis());
            write(new File(dir(context), "service.json"), state);
        } catch (Exception e) {
            Log.w(TAG, "keepalive: state", e);
        }
    }

    /** When the core process was last killed unexpectedly, or 0. */
    static long lastKill(Context context) {
        JSONObject killed = read(new File(dir(context), "killed.json"));
        return killed == null ? 0 : killed.optLong("at");
    }

    /**
     * About when the last kill happened: the dead process's last state write (it is rewritten at
     * least every minute), else when the kill was noticed.
     */
    static long killedAround(Context context) {
        JSONObject killed = read(new File(dir(context), "killed.json"));
        if (killed == null) return 0;
        long seen = killed.optLong("last_seen");
        return seen > 0 ? seen : killed.optLong("at");
    }

    static int killCount(Context context) {
        JSONObject killed = read(new File(dir(context), "killed.json"));
        return killed == null ? 0 : killed.optInt("count");
    }

    /** How the service came back after the last kill ("system", "alarm", "watchdog", "app", ...), or "". */
    static String restoredBy(Context context) {
        JSONObject killed = read(new File(dir(context), "killed.json"));
        return killed == null ? "" : killed.optString("by", "");
    }

    /** The first start of a new {@code :core} process: if it follows a kill, note what brought it back. */
    static void noteRestoredBy(Context context, String by) {
        File file = new File(dir(context), "killed.json");
        JSONObject killed = read(file);
        if (killed == null || killed.has("by") || System.currentTimeMillis() - killed.optLong("at") > SAME_BOOT_MS) return;
        try {
            write(file, killed.put("by", by));
        } catch (Exception e) {
            Log.w(TAG, "keepalive: kill record", e);
        }
    }

    /** The last kill the owner has seen in the panel. */
    static long seenKill(Context context) { return readLong(new File(dir(context), "seen")); }

    static void markKillSeen(Context context, long at) { writeLong(new File(dir(context), "seen"), at); }

    static boolean batteryAsked(Context context) { return new File(dir(context), "battery-asked").isFile(); }

    static void markBatteryAsked(Context context) { writeLong(new File(dir(context), "battery-asked"), System.currentTimeMillis()); }

    static boolean ignoringBatteryOptimizations(Context context) {
        PowerManager power = context.getSystemService(PowerManager.class);
        return power != null && power.isIgnoringBatteryOptimizations(context.getPackageName());
    }

    // ---- ways back --------------------------------------------------------------------------

    private static PendingIntent restartIntent(Context context, int code, int flags) {
        Intent intent = new Intent(context, KeepAliveReceiver.class).setAction(ACTION_RESTART);
        return PendingIntent.getBroadcast(context, code, intent, PendingIntent.FLAG_IMMUTABLE | flags);
    }

    /**
     * A one-shot alarm that starts the service again after {@code delayMs} unless the owner stopped
     * it meanwhile (KeepAliveReceiver). Exact (setExactAndAllowWhileIdle) only where that needs no
     * permission (Android 11 and older) or the owner granted it anyway; otherwise inexact
     * (setAndAllowWhileIdle), which Android may delay by a minute or so. The app does not ask for
     * SCHEDULE_EXACT_ALARM: on Android 12+ the start from the alarm is allowed because the owner
     * exempted the app from battery optimization.
     */
    static void scheduleRestart(Context context, long delayMs) {
        setAlarm(context, ALARM_RESTART, delayMs);
    }

    /**
     * Keeps a restart alarm about a minute ahead while the core runs (called every few seconds by
     * the supervisor; it re-sets the alarm only every 30 seconds). A recents clean on MIUI/HyperOS
     * can kill the process before onTaskRemoved runs, so an alarm set only then may never exist;
     * this one is already registered, and clearing recents (unlike force stop) leaves alarms in
     * place. It never fires while the process is alive, and its own request code keeps it from
     * replacing a shorter one-shot restart.
     */
    static void armWatch(Context context) {
        long now = SystemClock.elapsedRealtime();
        synchronized (KeepAlive.class) {
            if (watchArmedAt != 0 && now - watchArmedAt < WATCH_MS - WATCH_REARM_MS) return;
            watchArmedAt = now;
        }
        setAlarm(context, ALARM_WATCH, WATCH_MS);
    }

    private static void setAlarm(Context context, int code, long delayMs) {
        if (stoppedByOwner(context)) return;
        AlarmManager alarms = context.getSystemService(AlarmManager.class);
        if (alarms == null) return;
        long at = SystemClock.elapsedRealtime() + delayMs;
        PendingIntent pending = restartIntent(context, code, PendingIntent.FLAG_UPDATE_CURRENT);
        try {
            if (Build.VERSION.SDK_INT < 31 || alarms.canScheduleExactAlarms()) {
                alarms.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, pending);
            } else {
                alarms.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, pending);
            }
        } catch (SecurityException e) {
            alarms.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, pending);
        }
    }

    /** Cancels both restart alarms (the owner stopped the service). */
    static void cancelRestart(Context context) {
        AlarmManager alarms = context.getSystemService(AlarmManager.class);
        for (int code : new int[] {ALARM_RESTART, ALARM_WATCH}) {
            PendingIntent pending = restartIntent(context, code, PendingIntent.FLAG_NO_CREATE);
            if (alarms != null && pending != null) {
                alarms.cancel(pending);
                pending.cancel();
            }
        }
        synchronized (KeepAlive.class) {
            watchArmedAt = 0;
        }
    }

    /** The watchdog: a persisted periodic job (every 15 minutes, survives reboots) that starts the service again. */
    static void scheduleWatchdog(Context context) {
        if (stoppedByOwner(context)) return;
        JobScheduler jobs = context.getSystemService(JobScheduler.class);
        if (jobs == null || jobs.getPendingJob(JOB_WATCHDOG) != null) return;
        JobInfo job = new JobInfo.Builder(JOB_WATCHDOG, new ComponentName(context, KeepAliveJob.class))
                .setPeriodic(WATCHDOG_MS)
                .setPersisted(true)  // RECEIVE_BOOT_COMPLETED
                .build();
        try {
            jobs.schedule(job);
        } catch (RuntimeException e) {
            Log.w(TAG, "keepalive: watchdog", e);
        }
    }

    static void cancelWatchdog(Context context) {
        JobScheduler jobs = context.getSystemService(JobScheduler.class);
        if (jobs != null) jobs.cancel(JOB_WATCHDOG);
    }

    // ---- files ------------------------------------------------------------------------------

    /** Wall-clock time of this boot (to tell a reboot from a kill), accurate to a few seconds. */
    private static long bootTime() { return System.currentTimeMillis() - SystemClock.elapsedRealtime(); }

    private static long installedAt(Context context) {
        try {
            return context.getPackageManager().getPackageInfo(context.getPackageName(), 0).lastUpdateTime;
        } catch (Exception e) {
            return 0;
        }
    }

    private static JSONObject read(File file) {
        try {
            return new JSONObject(new String(Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8));
        } catch (Exception e) {
            return null;
        }
    }

    private static void write(File file, JSONObject data) throws Exception {
        // Unique per write: several threads of one process (and the other process) may write at once.
        File temporary = new File(file.getPath() + "." + Process.myPid() + "." + TEMP.incrementAndGet() + ".tmp");
        Files.write(temporary.toPath(), data.toString().getBytes(StandardCharsets.UTF_8));
        if (!temporary.renameTo(file)) {
            //noinspection ResultOfMethodCallIgnored
            temporary.delete();
            throw new java.io.IOException("rename failed: " + file);
        }
    }

    private static long readLong(File file) {
        try {
            return Long.parseLong(new String(Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8).trim());
        } catch (Exception e) {
            return 0;
        }
    }

    private static void writeLong(File file, long value) {
        try {
            Files.write(file.toPath(), Long.toString(value).getBytes(StandardCharsets.UTF_8));
        } catch (Exception e) {
            Log.w(TAG, "keepalive: " + file.getName(), e);
        }
    }
}
