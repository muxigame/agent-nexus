package io.github.muxigame.agentnexus;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.TypedArray;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.File;
import java.io.RandomAccessFile;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

/**
 * The console window: the same page the core serves on loopback (as the desktop shell shows it),
 * in a WebView. Until the core answers, a status text with the end of the startup log. The core
 * runs in another process ({@code :core}, CoreService): its status comes from KeepAlive's state
 * file. The native "后台保活" panel (keep running in the background) opens from the splash, from the
 * notification ({@link #ACTION_KEEPALIVE}, {@code agentnexus://keepalive}) and by itself after the
 * core was killed unexpectedly (KeepAlive.lastKill newer than the last one seen).
 */
public final class MainActivity extends Activity {
    static final String ACTION_KEEPALIVE = "io.github.muxigame.agentnexus.KEEPALIVE";
    private static final int REQUEST_NOTIFICATIONS = 1;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private WebView web;
    private TextView splash;
    private LinearLayout splashBox;
    private Button startButton;
    private ScrollView panel;
    private LinearLayout panelBody;
    /** The kill the open panel reports (marked seen when the panel is closed). */
    private long panelKill;
    private boolean loaded;
    private String fragment;
    /** The version code offered in this window (asked once; again after the permission screen or the installer). */
    private long offered;
    private boolean installWanted;
    /** Set when install() hands over to the permission screen or the installer: onResume asks again. */
    private boolean awayToInstall;
    /** The version the user put off with "稍后", for as long as the app runs: not asked again unprompted. */
    private static volatile long declined;
    /** The last {@code asked_at} seen (Updates.askedAt): a newer one comes from "立即更新" in the settings page. */
    private static volatile String asked = "";

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        FrameLayout frame = new FrameLayout(this);
        web = new WebView(this);
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setTextZoom(100);
        web.setWebViewClient(new WebViewClient());
        web.setWebChromeClient(new WebChromeClient());
        web.setVisibility(View.GONE);
        splash = new TextView(this);
        splash.setGravity(Gravity.CENTER);
        splash.setPadding(48, 48, 48, 24);
        splash.setTextSize(15);
        splashBox = new LinearLayout(this);
        splashBox.setOrientation(LinearLayout.VERTICAL);
        splashBox.setGravity(Gravity.CENTER);
        splashBox.addView(splash);
        startButton = button("启动", v -> {
            CoreService.start(this);
            startButton.setVisibility(View.GONE);
        });
        startButton.setVisibility(View.GONE);
        splashBox.addView(startButton, wrap());
        splashBox.addView(button("后台保活设置", v -> showPanel()), wrap());
        panel = new ScrollView(this);
        panel.setBackgroundColor(themeBackground());
        panel.setVisibility(View.GONE);
        panelBody = new LinearLayout(this);
        panelBody.setOrientation(LinearLayout.VERTICAL);
        panelBody.setPadding(48, 48, 48, 48);
        panel.addView(panelBody);
        frame.addView(web);
        frame.addView(splashBox);
        frame.addView(panel);
        setContentView(frame);
        boolean askingNotifications = Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED;
        if (askingNotifications) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQUEST_NOTIFICATIONS);
        }
        handleLink(getIntent());
        installWanted = getIntent() != null && Updates.ACTION_INSTALL.equals(getIntent().getAction());
        // Opening the app does not undo the owner's "停止": the splash offers "启动" then.
        CoreService.startIfWanted(this, "app");
        if (!askingNotifications) maybeAskBattery();  // else after the notification question
        if (wantsPanel(getIntent()) || KeepAlive.lastKill(this) > KeepAlive.seenKill(this)) showPanel();
        handler.post(this::poll);
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(requestCode, permissions, results);
        if (requestCode == REQUEST_NOTIFICATIONS) maybeAskBattery();
        if (panel.getVisibility() == View.VISIBLE) fillPanel();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        handleLink(intent);
        if (wantsPanel(intent)) showPanel();
        if (Updates.ACTION_INSTALL.equals(intent.getAction())) {
            installWanted = true;
            offered = 0;
        }
        if (loaded && fragment != null) web.loadUrl(Runtime.consoleUrl(this) + fragment);
    }

    /** {@code agentnexus://...} links open a console page, as on the desktop. */
    private void handleLink(Intent intent) {
        Uri data = intent == null ? null : intent.getData();
        if (data != null && "agentnexus".equals(data.getScheme())) {
            if ("keepalive".equals(data.getHost())) {  // the native panel (wantsPanel), not a console page
                fragment = null;
                return;
            }
            String rest = data.getEncodedSchemeSpecificPart();
            fragment = rest == null ? null : "#" + rest.replaceFirst("^/+", "");
        }
    }

    private void poll() {
        if (isFinishing()) return;
        new Thread(() -> {
            boolean alive = Runtime.alive(this);
            String tail = alive ? "" : tail(Runtime.log(this), 1500);
            String status = KeepAlive.status(this);
            boolean stopped = KeepAlive.stoppedByOwner(this);
            boolean killed = KeepAlive.lastKill(this) > KeepAlive.seenKill(this);
            File update = null;
            String askedAt = "";
            if (alive) {
                try { update = Updates.pending(this); } catch (RuntimeException ignored) { }
                if (update != null) askedAt = Updates.askedAt(this);
            }
            File pendingUpdate = update;
            String pendingAsked = askedAt;
            handler.post(() -> {
                if (alive && !loaded) {
                    loaded = true;
                    web.loadUrl(Runtime.consoleUrl(this) + (fragment != null ? fragment : ""));
                    web.setVisibility(View.VISIBLE);
                    splashBox.setVisibility(View.GONE);
                } else if (!alive) {
                    loaded = false;
                    web.setVisibility(View.GONE);
                    splashBox.setVisibility(View.VISIBLE);
                    splash.setText("Agent Nexus\n\n" + status + (tail.isEmpty() || stopped ? "" : "\n\n" + tail));
                    startButton.setVisibility(stopped ? View.VISIBLE : View.GONE);
                }
                if (killed && panel.getVisibility() != View.VISIBLE) showPanel();  // killed while the window was open
                if (pendingUpdate != null && !pendingAsked.isEmpty() && !pendingAsked.equals(asked)) {
                    asked = pendingAsked;  // "立即更新" in the settings page: ask now, even after "稍后"
                    offered = 0;
                    declined = 0;
                }
                if (pendingUpdate != null) offerUpdate(pendingUpdate);
                handler.postDelayed(this::poll, alive ? 3000 : 1000);
            });
        }, "anx-poll").start();
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (panel.getVisibility() == View.VISIBLE) fillPanel();  // back from a settings screen
        if (awayToInstall) {  // back from the "install unknown apps" screen or the installer: ask again if still pending
            awayToInstall = false;
            offered = 0;
        }
    }

    /** A downloaded update (Updates.pending): ask once per window, then hand it to the installer. */
    private void offerUpdate(File apk) {
        long code = Updates.versionCode(this, apk);
        if (code == offered || isFinishing()) return;
        offered = code;
        if (installWanted) {  // the user tapped the notification
            installWanted = false;
            install(apk);
            return;
        }
        if (code == declined) return;  // "稍后": the notification or the settings page can still install it
        new AlertDialog.Builder(this)
                .setTitle("更新 Agent Nexus")
                .setMessage("新版本 " + Updates.versionName(this, apk) + " 已下载。安装期间 Agent Nexus 会短暂断开，装好后自动重新连接。")
                .setPositiveButton("安装", (dialog, which) -> install(apk))
                .setNegativeButton("稍后", (dialog, which) -> declined = code)
                .show();
    }

    private void install(File apk) {
        awayToInstall = true;
        try {
            if (Updates.needsPermission(this)) {
                // One-time: Settings > Apps > special access > Install unknown apps > Agent Nexus.
                startActivity(Updates.permissionIntent(this));
            } else {
                startActivity(Updates.installIntent(this, apk));
            }
        } catch (RuntimeException e) {
            splash.setText("无法打开系统安装程序：" + e);
        }
    }

    static String tail(File file, int bytes) {
        try (RandomAccessFile in = new RandomAccessFile(file, "r")) {
            long start = Math.max(0, in.length() - bytes);
            byte[] data = new byte[(int) (in.length() - start)];
            in.seek(start);
            in.readFully(data);
            return new String(data, StandardCharsets.UTF_8);
        } catch (Exception e) {
            return "";
        }
    }

    // ---- 后台保活 (keep running in the background) ---------------------------------------------

    private static boolean wantsPanel(Intent intent) {
        if (intent == null) return false;
        Uri data = intent.getData();
        return ACTION_KEEPALIVE.equals(intent.getAction())
                || (data != null && "agentnexus".equals(data.getScheme()) && "keepalive".equals(data.getHost()));
    }

    private boolean notificationsAllowed() {
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            return false;
        }
        android.app.NotificationManager manager = getSystemService(android.app.NotificationManager.class);
        return manager == null || manager.areNotificationsEnabled();
    }

    /** Once per install: explain, then the system's "ignore battery optimization" request. */
    private void maybeAskBattery() {
        if (isFinishing() || KeepAlive.batteryAsked(this) || KeepAlive.ignoringBatteryOptimizations(this)) return;
        KeepAlive.markBatteryAsked(this);
        new AlertDialog.Builder(this)
                .setTitle("允许 Agent Nexus 在后台运行")
                .setMessage("Agent Nexus 要一直保持与网关的连接，你才能随时从电脑或 AI 远程使用这台手机。"
                        + "接下来系统会询问是否允许它不受电池优化限制，请选“允许”。"
                        + "这也让它被系统清理后能自己重新启动。\n\n"
                        + "之后可以在“后台保活设置”里再开启自启动、省电策略“无限制”和锁定最近任务卡片。")
                .setPositiveButton("继续", (dialog, which) -> OemSettings.requestIgnoreBatteryOptimizations(this))
                .setNegativeButton("暂不", null)
                .show();
    }

    private void showPanel() {
        panelKill = KeepAlive.lastKill(this);
        fillPanel();
        panel.setVisibility(View.VISIBLE);
        panel.scrollTo(0, 0);
    }

    private void closePanel() {
        if (panelKill > 0) KeepAlive.markKillSeen(this, panelKill);
        panel.setVisibility(View.GONE);
    }

    /** The panel's content, rebuilt with the current state (also when coming back from a settings screen). */
    private void fillPanel() {
        panelBody.removeAllViews();
        text("后台保活", 22);
        long kill = KeepAlive.lastKill(this);
        if (kill > 0 && kill > KeepAlive.seenKill(this)) {
            String when = new SimpleDateFormat("M月d日 HH:mm", Locale.CHINA).format(new Date(KeepAlive.killedAround(this)));
            String by = restoredByText(KeepAlive.restoredBy(this));
            TextView warning = text("检测到 Agent Nexus 在 " + when + " 前后被结束（清理最近任务、强制停止或系统回收）"
                    + (by.isEmpty() ? "" : "，之后" + by + "把它重新启动")
                    + "。共 " + KeepAlive.killCount(this) + " 次。按下面的步骤设置后，清理后台时它通常不会再被关掉，或者很快自己恢复（几秒到一两分钟，取决于手机）。", 15);
            warning.setTextColor(0xFFE0533D);
        }
        text("微信、QQ 这类应用是手机厂商默认放进白名单的，普通应用做不到。Agent Nexus 用前台服务（常驻通知）运行，"
                + "被清理后会尝试自己重新启动；但在小米/红米（HyperOS、MIUI）等手机上，系统默认会拦下这些重启，"
                + "需要你手动打开下面几项，它才能在后台存活或自己恢复。", 14);

        boolean battery = KeepAlive.ignoringBatteryOptimizations(this);
        heading("1. 电池优化：" + (battery ? "已允许后台运行" : "未允许（被清理后无法自己重启）"));
        if (!battery) panelBody.addView(button("允许后台运行", v -> OemSettings.requestIgnoreBatteryOptimizations(this)), wrap());

        boolean notifications = notificationsAllowed();
        heading("2. 通知：" + (notifications ? "已允许" : "未允许（通知用于显示运行状态和“停止”按钮）"));
        if (!notifications) {
            panelBody.addView(button("打开通知设置", v -> OemSettings.openNotificationSettings(this)), wrap());
        }

        OemSettings.Brand brand = OemSettings.brand();
        if (OemSettings.hasAutostart()) {
            heading("3. 自启动：打开");
            text(brand == OemSettings.Brand.XIAOMI
                    ? "在“自启动管理”里找到 Agent Nexus 并打开开关（应用无法读取这个开关的状态，请自己确认）。"
                    + "如果打开的不是这个页面：设置 → 应用设置 → 应用管理 → Agent Nexus → 自启动。"
                    : "在厂商的“自启动 / 应用启动管理”里允许 Agent Nexus 自动启动、关联启动和后台活动（应用无法读取这个开关的状态，请自己确认）。", 14);
            panelBody.addView(button("打开自启动设置", v -> OemSettings.openAutostart(this)), wrap());
        }
        heading((OemSettings.hasAutostart() ? "4" : "3") + ". 省电策略：无限制");
        text(brand == OemSettings.Brand.XIAOMI
                ? "在“省电策略”里选“无限制”。如果打开的不是这个页面：设置 → 应用设置 → 应用管理 → Agent Nexus → 省电策略 → 无限制。"
                : "在应用的电池设置里选“不限制 / 允许后台活动”。如果打开的是“电池优化”列表，找到 Agent Nexus 选“不优化”；"
                        + "也可以在 设置 → 应用 → Agent Nexus → 电池（耗电）里允许后台活动。", 14);
        panelBody.addView(button("打开省电策略", v -> OemSettings.openBattery(this)), wrap());

        heading((OemSettings.hasAutostart() ? "5" : "4") + ". 锁定最近任务卡片");
        text(OemSettings.lockHint(), 14);

        text("系统设置里的“强制停止”会让 Android 取消应用的所有自动重启，之后需要打开一次 Agent Nexus。", 13);
        panelBody.addView(button("应用详情（系统设置）", v -> {
            try { startActivity(OemSettings.appDetails(this)); } catch (RuntimeException ignored) { }
        }), wrap());

        boolean stopped = KeepAlive.stoppedByOwner(this);
        heading("服务：" + (stopped ? "已由你停止，不会自动重启" : KeepAlive.status(this)));
        panelBody.addView(button(stopped ? "启动服务" : "停止服务（不再自动重启）", v -> {
            if (KeepAlive.stoppedByOwner(this)) CoreService.start(this); else CoreService.stop(this);
            handler.postDelayed(this::fillPanel, 500);
        }), wrap());
        panelBody.addView(button("完成", v -> closePanel()), wrap());
    }

    private static String restoredByText(String by) {
        switch (by) {
            case "system": return "系统";
            case "alarm": return "重启闹钟";
            case "watchdog": return "定时检查";
            case "boot": return "开机启动";
            case "app": return "打开应用";
            default: return "";
        }
    }

    private TextView text(String value, int size) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(size);
        view.setPadding(0, 12, 0, 12);
        panelBody.addView(view);
        return view;
    }

    private void heading(String value) {
        TextView view = text(value, 16);
        view.setTypeface(view.getTypeface(), android.graphics.Typeface.BOLD);
        view.setPadding(0, 32, 0, 8);
    }

    private Button button(String label, View.OnClickListener listener) {
        Button button = new Button(this);
        button.setText(label);
        button.setAllCaps(false);
        button.setOnClickListener(listener);
        return button;
    }

    private static LinearLayout.LayoutParams wrap() {
        return new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
    }

    private int themeBackground() {
        TypedArray values = getTheme().obtainStyledAttributes(new int[]{android.R.attr.colorBackground});
        try {
            return values.getColor(0, 0xFF000000);
        } finally {
            values.recycle();
        }
    }

    @Override
    public void onBackPressed() {
        if (panel.getVisibility() == View.VISIBLE) {
            closePanel();
            return;
        }
        if (web.getVisibility() == View.VISIBLE && web.canGoBack()) web.goBack();
        else moveTaskToBack(true);  // the core keeps running; quit from the console or the notification
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        web.destroy();
        super.onDestroy();
    }
}
