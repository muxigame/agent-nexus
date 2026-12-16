package io.github.muxigame.agentnexus;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/**
 * Login autostart's counterpart: start the core after a reboot and after the app was updated,
 * unless the owner stopped it (KeepAlive.stoppedByOwner).
 */
public final class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        String action = intent.getAction();
        if (Intent.ACTION_BOOT_COMPLETED.equals(action) || Intent.ACTION_MY_PACKAGE_REPLACED.equals(action)) {
            CoreService.startIfWanted(context, Intent.ACTION_BOOT_COMPLETED.equals(action) ? "boot" : "update");
        }
    }
}
