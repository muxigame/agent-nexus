package io.github.muxigame.agentnexus;

import android.app.Activity;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import android.util.Log;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Deep links into the phone maker's own "autostart" and per-app battery screens, for the
 * keep-alive panel. These screens are not public API: every candidate is tried in turn
 * (ActivityNotFoundException / SecurityException mean "not on this phone or this version"), and
 * the app's own system settings page is the fallback that always exists.
 */
final class OemSettings {
    private static final String TAG = "AgentNexus";

    enum Brand { XIAOMI, HUAWEI, HONOR, OPPO, VIVO, SAMSUNG, OTHER }

    private OemSettings() {}

    static Brand brand() {
        String maker = (Build.MANUFACTURER + " " + Build.BRAND).toLowerCase(Locale.ROOT);
        if (maker.contains("xiaomi") || maker.contains("redmi") || maker.contains("poco")) return Brand.XIAOMI;
        if (maker.contains("honor")) return Brand.HONOR;
        if (maker.contains("huawei")) return Brand.HUAWEI;
        if (maker.contains("oppo") || maker.contains("realme") || maker.contains("oneplus")) return Brand.OPPO;
        if (maker.contains("vivo") || maker.contains("iqoo")) return Brand.VIVO;
        if (maker.contains("samsung")) return Brand.SAMSUNG;
        return Brand.OTHER;
    }

    /** Whether this phone has a separate "autostart" switch worth a button. */
    static boolean hasAutostart() {
        Brand brand = brand();
        return brand != Brand.SAMSUNG && brand != Brand.OTHER;
    }

    private static Intent component(String pkg, String cls) {
        return new Intent().setComponent(new ComponentName(pkg, cls));
    }

    /** The maker's autostart (自启动 / 自启动管理 / 应用启动管理) screen. */
    static boolean openAutostart(Activity activity) {
        List<Intent> candidates = new ArrayList<>();
        switch (brand()) {
            case XIAOMI:
                candidates.add(component("com.miui.securitycenter", "com.miui.permcenter.autostart.AutoStartManagementActivity"));
                candidates.add(new Intent("miui.intent.action.OP_AUTO_START").addCategory(Intent.CATEGORY_DEFAULT));
                break;
            case HONOR:
            case HUAWEI:
                // Honor's own system manager first; older Honor phones run Huawei's.
                if (brand() == Brand.HONOR) {
                    candidates.add(component("com.hihonor.systemmanager", "com.hihonor.systemmanager.startupmgr.ui.StartupNormalAppListActivity"));
                }
                candidates.add(component("com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity"));
                candidates.add(component("com.huawei.systemmanager", "com.huawei.systemmanager.appcontrol.activity.StartupAppControlActivity"));
                candidates.add(component("com.huawei.systemmanager", "com.huawei.systemmanager.optimize.process.ProtectActivity"));
                break;
            case OPPO:
                candidates.add(component("com.coloros.safecenter", "com.coloros.safecenter.startupapp.StartupAppListActivity"));
                candidates.add(component("com.coloros.safecenter", "com.coloros.safecenter.permission.startup.StartupAppListActivity"));
                candidates.add(component("com.oplus.safecenter", "com.oplus.safecenter.startupapp.StartupAppListActivity"));
                candidates.add(component("com.oppo.safe", "com.oppo.safe.permission.startup.StartupAppListActivity"));
                candidates.add(component("com.oneplus.security", "com.oneplus.security.chainlaunch.view.ChainLaunchAppListActivity"));
                break;
            case VIVO:
                candidates.add(component("com.vivo.permissionmanager", "com.vivo.permissionmanager.activity.BgStartUpManagerActivity"));
                candidates.add(component("com.iqoo.secure", "com.iqoo.secure.ui.phoneoptimize.BgStartUpManager"));
                candidates.add(component("com.iqoo.secure", "com.iqoo.secure.ui.phoneoptimize.AddWhiteListActivity"));
                break;
            default:
                break;
        }
        return open(activity, candidates);
    }

    /** The maker's per-app battery screen (省电策略 → 无限制, 应用启动管理, 允许后台活动, ...). */
    static boolean openBattery(Activity activity) {
        String pkg = activity.getPackageName();
        List<Intent> candidates = new ArrayList<>();
        switch (brand()) {
            case XIAOMI:
                candidates.add(component("com.miui.powerkeeper", "com.miui.powerkeeper.ui.HiddenAppsConfigActivity")
                        .putExtra("package_name", pkg).putExtra("package_label", "Agent Nexus"));
                candidates.add(new Intent("miui.intent.action.HIDDEN_APPS_CONFIG_ACTIVITY")
                        .putExtra("package_name", pkg).putExtra("package_label", "Agent Nexus"));
                break;
            case HONOR:
            case HUAWEI:
                candidates.add(component("com.huawei.systemmanager", "com.huawei.systemmanager.power.ui.HwPowerManagerActivity"));
                break;
            case OPPO:
                // ColorOS 12+ / OxygenOS 12+ (com.oplus.battery), then ColorOS 11 and older.
                candidates.add(component("com.oplus.battery", "com.oplus.powermanager.fuelgaue.PowerControlActivity"));
                candidates.add(component("com.oplus.battery", "com.oplus.powermanager.fuelgaue.PowerUsageModelActivity"));
                candidates.add(component("com.coloros.oppoguardelf", "com.coloros.powermanager.fuelgaue.PowerUsageModelActivity"));
                candidates.add(component("com.coloros.oppoguardelf", "com.coloros.powermanager.fuelgaue.PowerSaverModeActivity"));
                break;
            case VIVO:
                candidates.add(component("com.vivo.abe", "com.vivo.applicationbehaviorengine.ui.ExcessivePowerManagerActivity"));
                break;
            case SAMSUNG:
                candidates.add(component("com.samsung.android.lool", "com.samsung.android.sm.battery.ui.BatteryActivity"));
                candidates.add(component("com.samsung.android.sm", "com.samsung.android.sm.ui.battery.BatteryActivity"));
                break;
            default:
                break;
        }
        candidates.add(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
        return open(activity, candidates);
    }

    /** The system's "ignore battery optimization" request for this app (REQUEST_IGNORE_BATTERY_OPTIMIZATIONS). */
    static boolean requestIgnoreBatteryOptimizations(Activity activity) {
        List<Intent> candidates = new ArrayList<>();
        candidates.add(new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:" + activity.getPackageName())));
        candidates.add(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
        return open(activity, candidates);
    }

    static boolean openNotificationSettings(Activity activity) {
        List<Intent> candidates = new ArrayList<>();
        candidates.add(new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, activity.getPackageName()));
        return open(activity, candidates);
    }

    static Intent appDetails(Context context) {
        return new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + context.getPackageName()));
    }

    /** The first candidate that opens; else the app's system settings page. */
    private static boolean open(Activity activity, List<Intent> candidates) {
        candidates.add(appDetails(activity));
        for (Intent intent : candidates) {
            try {
                activity.startActivity(intent);
                return true;
            } catch (RuntimeException e) {  // ActivityNotFoundException, SecurityException (not exported)
                Log.i(TAG, "keepalive: no " + intent + " (" + e.getClass().getSimpleName() + ")");
            }
        }
        return false;
    }

    /** How to lock the app's card in recents on this phone, in Chinese. */
    static String lockHint() {
        switch (brand()) {
            case XIAOMI:
                return "打开最近任务（从屏幕底部上滑并停住），长按 Agent Nexus 的卡片（或把卡片向下拖），点锁形图标“锁定”。卡片上出现小锁后，“一键清理”不会再清掉它。";
            case HUAWEI:
            case HONOR:
                return "打开最近任务，把 Agent Nexus 的卡片向下拖，出现小锁即已锁定；一键清理不会清掉加锁的应用。";
            case OPPO:
                return "打开最近任务，点 Agent Nexus 卡片右上角的“⋮”（或长按卡片），选“锁定”。";
            case VIVO:
                return "打开最近任务，把 Agent Nexus 的卡片向下拖（或长按卡片）并选“锁定”。";
            case SAMSUNG:
                return "打开最近任务，点 Agent Nexus 卡片上方的图标，选“保持打开”（锁定此应用）。另在“设置 → 电池 → 后台使用限制 → 永不休眠的应用”里加入 Agent Nexus。";
            default:
                return "如果最近任务里的卡片可以锁定（长按或下拉卡片），请锁定 Agent Nexus。";
        }
    }
}
