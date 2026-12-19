package com.wg5eek.pocketchirp.engine;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Bundle;
import android.os.Build;
import android.net.Uri;
import android.provider.Settings;
import android.view.Gravity;
import android.widget.Button;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.Space;
import android.widget.TextView;

/**
 * Minimal launcher information screen for the PocketCHIRP CHIRP Engine.
 *
 * The Engine is a companion/service APK and is not a standalone application.
 * This Activity intentionally does not start, stop, bind, or otherwise alter
 * PocketChirpEngineService. It only explains the companion relationship and
 * lets the user close the launcher task.
 */
public final class EngineInfoActivity extends Activity {

    private int dp(float value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setGravity(Gravity.CENTER_HORIZONTAL);
        root.setPadding(dp(28), dp(48), dp(28), dp(32));
        root.setBackgroundColor(Color.WHITE);

        ImageView icon = new ImageView(this);
        icon.setImageResource(R.mipmap.ic_launcher);
        icon.setContentDescription("PocketCHIRP CHIRP Engine");
        LinearLayout.LayoutParams iconParams = new LinearLayout.LayoutParams(dp(96), dp(96));
        iconParams.bottomMargin = dp(24);
        root.addView(icon, iconParams);

        TextView title = new TextView(this);
        title.setText("PocketCHIRP CHIRP Engine");
        title.setTextColor(Color.rgb(24, 24, 24));
        title.setTextSize(24);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        title.setGravity(Gravity.CENTER);
        root.addView(title, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));

        TextView message = new TextView(this);
        message.setText("This companion engine requires the PocketCHIRP main app.\n\n"
                + "It provides CHIRP radio-driver support to PocketCHIRP and does not operate as a standalone app.");
        message.setTextColor(Color.rgb(72, 72, 72));
        message.setTextSize(17);
        message.setGravity(Gravity.CENTER);
        message.setLineSpacing(0f, 1.15f);
        LinearLayout.LayoutParams messageParams = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        messageParams.topMargin = dp(18);
        root.addView(message, messageParams);

        if (isXiaomiFamilyDevice()) {
            TextView batteryNote = new TextView(this);
            batteryNote.setText(xiaomiDeviceFamilyLabel()
                    + " battery management can stop this Engine while PocketCHIRP is communicating with a radio. "
                    + "For reliable reads and writes, set this Engine to No restrictions.");
            batteryNote.setTextColor(Color.rgb(178, 92, 0));
            batteryNote.setTextSize(14);
            batteryNote.setGravity(Gravity.CENTER);
            batteryNote.setLineSpacing(0f, 1.12f);
            LinearLayout.LayoutParams batteryNoteParams = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT);
            batteryNoteParams.topMargin = dp(22);
            root.addView(batteryNote, batteryNoteParams);

            Button battery = new Button(this);
            battery.setText("Open Battery Settings");
            battery.setTextSize(16);
            battery.setAllCaps(false);
            battery.setContentDescription(
                    "Open PocketCHIRP CHIRP Engine battery settings and choose No restrictions");
            battery.setOnClickListener(v -> openBatterySettings());
            LinearLayout.LayoutParams batteryParams = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, dp(52));
            batteryParams.topMargin = dp(12);
            root.addView(battery, batteryParams);
        }

        Space spacer = new Space(this);
        root.addView(spacer, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));

        Button close = new Button(this);
        close.setText("Close");
        close.setTextSize(17);
        close.setAllCaps(false);
        close.setOnClickListener(v -> finishAndRemoveTask());
        LinearLayout.LayoutParams buttonParams = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, dp(52));
        buttonParams.topMargin = dp(28);
        root.addView(close, buttonParams);

        setContentView(root);
    }

    private boolean isXiaomiFamilyDevice() {
        String identity = (String.valueOf(Build.MANUFACTURER) + " "
                + String.valueOf(Build.BRAND) + " "
                + String.valueOf(Build.DEVICE) + " "
                + String.valueOf(Build.PRODUCT)).toLowerCase(java.util.Locale.US);
        return identity.contains("xiaomi")
                || identity.contains("redmi")
                || identity.contains("poco");
    }

    private String xiaomiDeviceFamilyLabel() {
        String identity = (String.valueOf(Build.BRAND) + " "
                + String.valueOf(Build.MODEL)).toLowerCase(java.util.Locale.US);
        if (identity.contains("poco")) return "POCO";
        if (identity.contains("redmi")) return "Redmi";
        return "Xiaomi";
    }

    private void openBatterySettings() {
        try {
            Intent miui = new Intent();
            miui.setClassName(
                    "com.miui.powerkeeper",
                    "com.miui.powerkeeper.ui.HiddenAppsConfigActivity");
            miui.putExtra("package_name", getPackageName());
            miui.putExtra("package_label", "PocketCHIRP CHIRP Engine");
            startActivity(miui);
            return;
        } catch (Exception ignored) {
            // Xiaomi's private component can move between MIUI/HyperOS builds.
        }

        try {
            startActivity(new Intent(
                    Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.parse("package:" + getPackageName())));
            return;
        } catch (Exception ignored) {
        }

        try {
            startActivity(new Intent(Settings.ACTION_BATTERY_SAVER_SETTINGS));
        } catch (Exception ignored) {
            android.widget.Toast.makeText(
                    this,
                    "Open Settings > Apps > PocketCHIRP CHIRP Engine > Battery and choose No restrictions.",
                    android.widget.Toast.LENGTH_LONG
            ).show();
        }
    }

    @Override
    public void onBackPressed() {
        finishAndRemoveTask();
    }
}
