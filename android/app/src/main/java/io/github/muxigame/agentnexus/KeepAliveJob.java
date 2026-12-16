package io.github.muxigame.agentnexus;

import android.app.job.JobParameters;
import android.app.job.JobService;

/**
 * The watchdog (KeepAlive.scheduleWatchdog): every 15 minutes, and after a reboot, start the
 * service again unless the owner stopped it or it is already a foreground service. Runs in
 * {@code :core} like the service.
 */
public final class KeepAliveJob extends JobService {
    @Override
    public boolean onStartJob(JobParameters params) {
        if (!CoreService.foreground) CoreService.startIfWanted(this, "watchdog");
        return false;  // nothing left running for the job
    }

    @Override
    public boolean onStopJob(JobParameters params) { return true; }
}
