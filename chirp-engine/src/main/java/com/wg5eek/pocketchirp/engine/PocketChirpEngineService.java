package com.wg5eek.pocketchirp.engine;

import android.app.AppOpsManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Binder;
import android.os.Build;
import android.os.IBinder;
import android.os.ParcelFileDescriptor;
import android.os.Process;
import android.util.Base64;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import com.wg5eek.pocketchirp.IPocketChirpEngine;
import com.wg5eek.pocketchirp.IPocketChirpTransport;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicInteger;

/** GPL companion service. No PocketCHIRP UI, billing, cloud, USB or BLE code. */
public final class PocketChirpEngineService extends Service {
    // PocketCHIRP Engine lifecycle hardening: IPC7 baseline + active-radio foreground protection.
    private static final String TAG = "PocketChirpEngineSvc";
    private volatile String engineProcessState = "STARTING";
    private volatile int engineLastTrimLevel = -1;
    private volatile long engineLastTrimElapsedMs = 0L;

    // Active radio I/O protection. The Engine is a separate APK/process, so a
    // visible PocketCHIRP activity alone is not enough on aggressive OEM builds.
    // Keep the Engine itself in foreground-service state for the exact duration
    // of physical radio probe/read/backup/write calls.
    private static final String RADIO_IO_CHANNEL = "pocketchirp_engine_radio_io";
    private static final int RADIO_IO_NOTIFICATION_ID = 510542;
    private final AtomicInteger activeRadioOperations = new AtomicInteger(0);
    // Serialize all calls into the Python bridge module. AIDL Binder dispatches
    // requests on a thread pool, and bridge.py holds shared module-level state
    // without internal locks.
    private final Object engineCallLock = new Object();

    public static final int IPC_VERSION = 7;
    public static final int IPC_MIN_COMPAT_VERSION = 7;
    private final String engineInstanceId = java.util.UUID.randomUUID().toString();
    private static final int MAX_IMAGE_BYTES = 32 * 1024 * 1024;
    private static final int MAX_DRIVER_BYTES = 2 * 1024 * 1024;
    private static final int MAX_EDIT_BUNDLE_BYTES = 16 * 1024 * 1024;

    /*
     * PocketCHIRP and the CHIRP Engine are separate Google Play packages and
     * can therefore have different Play App Signing certificates.
     *
     * Do not replace this with a signature-level manifest permission unless
     * both Play listings are intentionally configured to use the same signing
     * certificate. Android checks a service permission before onBind/Binder
     * dispatch, which is exactly what caused the Store-installed bind failure.
     *
     * Instead, every incoming AIDL transaction is authenticated using the UID
     * supplied by Binder. AppOpsManager.checkPackage verifies that Android has
     * assigned the exact PocketCHIRP package name to that UID; the caller
     * cannot choose or spoof this UID value.
     */
    private static final String ALLOWED_CLIENT_PACKAGE = "com.wg5eek.pocketchirp";

    /*
     * Optional defense-in-depth signing-certificate allowlist (lowercase hex SHA-256,
     * no colons). Left empty by default so builds never lock themselves out.
     * To enforce cert pinning, add both your Google Play App Signing certificate
     * SHA-256 and your local upload/debug certificate SHA-256 here.
     */
    private static final java.util.Set<String> ALLOWED_CLIENT_CERT_SHA256 =
            java.util.Collections.unmodifiableSet(new java.util.HashSet<>(
                    java.util.Arrays.asList(
                            // Example: "0123456789abcdef..."
                    )));

    @Override public void onCreate() {
        super.onCreate();
        ensureRadioIoNotificationChannel();
        android.util.Log.i(TAG, "Engine process created pid=" + Process.myPid()
                + " api=" + android.os.Build.VERSION.SDK_INT
                + " release=" + android.os.Build.VERSION.RELEASE
                + " manufacturer=" + android.os.Build.MANUFACTURER
                + " model=" + android.os.Build.MODEL);
        setEngineProcessStateSummary("STARTING");
        if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
        bridge();
        setEngineProcessStateSummary("READY");
    }

    @Override public void onTrimMemory(int level) {
        super.onTrimMemory(level);
        engineLastTrimLevel = level;
        engineLastTrimElapsedMs = android.os.SystemClock.elapsedRealtime();
        publishEngineProcessStateSummary();
        android.util.Log.w(TAG, "Engine onTrimMemory level=" + level
                + " state=" + engineProcessState
                + " pid=" + Process.myPid());
    }

    @Override public void onLowMemory() {
        super.onLowMemory();
        engineLastTrimLevel = Math.max(engineLastTrimLevel, 80);
        engineLastTrimElapsedMs = android.os.SystemClock.elapsedRealtime();
        publishEngineProcessStateSummary();
        android.util.Log.w(TAG, "Engine onLowMemory state=" + engineProcessState
                + " pid=" + Process.myPid());
    }

    @Override public void onDestroy() {
        activeRadioOperations.set(0);
        try {
            stopForeground(STOP_FOREGROUND_REMOVE);
        } catch (RuntimeException ignored) { }
        android.util.Log.w(TAG, "Engine service destroyed pid=" + Process.myPid()
                + " instance=" + engineInstanceId);
        super.onDestroy();
    }

    @Override public void onTimeout(int startId, int fgsType) {
        // Android 15+ (targetSdk 36) terminates dataSync foreground services
        // that exceed the system timeout unless stopped here. Never acquire
        // engineCallLock on the main thread.
        activeRadioOperations.set(0);
        try {
            stopForeground(STOP_FOREGROUND_REMOVE);
        } catch (RuntimeException ignored) { }
        setEngineProcessStateSummary("FGS_TIMEOUT");
        android.util.Log.w(TAG, "Engine foreground service timed out startId="
                + startId + " fgsType=" + fgsType + " pid=" + Process.myPid());
        stopSelf(startId);
    }

    private void ensureRadioIoNotificationChannel() {
        if (Build.VERSION.SDK_INT < 26) return;
        NotificationManager nm =
                (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (nm == null || nm.getNotificationChannel(RADIO_IO_CHANNEL) != null) return;

        NotificationChannel channel = new NotificationChannel(
                RADIO_IO_CHANNEL,
                "PocketCHIRP Engine radio I/O",
                NotificationManager.IMPORTANCE_LOW);
        channel.setDescription(
                "Keeps the PocketCHIRP CHIRP Engine active during radio programming.");
        channel.setShowBadge(false);
        nm.createNotificationChannel(channel);
    }

    private Notification buildRadioIoNotification(String operation) {
        String text = operation == null || operation.trim().isEmpty()
                ? "Radio operation in progress"
                : operation.trim() + " in progress";

        Notification.Builder builder = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, RADIO_IO_CHANNEL)
                : new Notification.Builder(this);

        return builder
                .setSmallIcon(com.wg5eek.pocketchirp.engine.R.mipmap.ic_launcher)
                .setContentTitle("PocketCHIRP CHIRP Engine")
                .setContentText(text)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setCategory(Notification.CATEGORY_SERVICE)
                .build();
    }

    private void beginForegroundRadioOperation(String operation) {
        int active = activeRadioOperations.incrementAndGet();
        if (active != 1) {
            android.util.Log.i(TAG, "Engine radio protection nested count=" + active
                    + " operation=" + operation);
            return;
        }

        Notification notification = buildRadioIoNotification(operation);
        try {
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(
                        RADIO_IO_NOTIFICATION_ID,
                        notification,
                        ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
            } else {
                startForeground(RADIO_IO_NOTIFICATION_ID, notification);
            }
            android.util.Log.i(TAG, "ENGINE RADIO I/O FOREGROUND active: " + operation
                    + " pid=" + Process.myPid());
        } catch (RuntimeException e) {
            activeRadioOperations.set(0);
            android.util.Log.e(TAG,
                    "Unable to promote CHIRP Engine during active radio I/O", e);
            throw e;
        }
    }

    private void endForegroundRadioOperation(String operation) {
        int active = activeRadioOperations.decrementAndGet();
        if (active > 0) return;
        if (active < 0) activeRadioOperations.set(0);

        try {
            stopForeground(STOP_FOREGROUND_REMOVE);
        } catch (RuntimeException ignored) { }
        android.util.Log.i(TAG, "ENGINE RADIO I/O FOREGROUND released: " + operation
                + " pid=" + Process.myPid());
    }

    private void publishEngineProcessStateSummary() {
        if (android.os.Build.VERSION.SDK_INT < 30) return;
        try {
            android.app.ActivityManager am =
                    (android.app.ActivityManager) getSystemService(ACTIVITY_SERVICE);
            if (am == null) return;

            long trimAgeMs = engineLastTrimElapsedMs > 0L
                    ? Math.max(0L, android.os.SystemClock.elapsedRealtime()
                            - engineLastTrimElapsedMs)
                    : Long.MAX_VALUE;
            boolean recentTrim = engineLastTrimLevel >= 0
                    && trimAgeMs <= 10L * 60L * 1000L;
            String text = "ipc7|state=" + engineProcessState
                    + (recentTrim
                        ? "|trim=" + engineLastTrimLevel
                            + "|trimAgeSec=" + (trimAgeMs / 1000L)
                        : "");
            byte[] bytes = text.getBytes(StandardCharsets.UTF_8);
            if (bytes.length > 128) {
                bytes = java.util.Arrays.copyOf(bytes, 128);
            }
            am.setProcessStateSummary(bytes);
        } catch (RuntimeException e) {
            android.util.Log.w(TAG, "Unable to set Engine process-state summary", e);
        }
    }

    private void setEngineProcessStateSummary(String state) {
        engineProcessState = state == null ? "UNKNOWN" : state;
        publishEngineProcessStateSummary();
    }


    private static String engineExitReasonName(int reason) {
        switch (reason) {
            case 0: return "UNKNOWN";
            case 1: return "EXIT_SELF";
            case 2: return "SIGNALED";
            case 3: return "LOW_MEMORY";
            case 4: return "CRASH";
            case 5: return "CRASH_NATIVE";
            case 6: return "ANR";
            case 7: return "INITIALIZATION_FAILURE";
            case 8: return "PERMISSION_CHANGE";
            case 9: return "EXCESSIVE_RESOURCE_USAGE";
            case 10: return "USER_REQUESTED";
            case 11: return "USER_STOPPED";
            case 12: return "DEPENDENCY_DIED";
            case 13: return "OTHER";
            case 14: return "FREEZER";
            case 15: return "PACKAGE_STATE_CHANGE";
            case 16: return "PACKAGE_UPDATED";
            case 17: return "MEMORY_LIMITER";
            case 18: return "ANOMALY";
            default: return "REASON_" + reason;
        }
    }

    private boolean lowMemoryKillReportSupported() {
        if (android.os.Build.VERSION.SDK_INT < 30) return false;
        try {
            return android.app.ActivityManager.isLowMemoryKillReportSupported();
        } catch (RuntimeException e) {
            android.util.Log.w(TAG,
                    "Unable to query low-memory kill reporting support", e);
            return false;
        }
    }

    private void appendPreviousEngineExitInfo(org.json.JSONObject o) {
        if (android.os.Build.VERSION.SDK_INT < 30) return;
        try {
            android.app.ActivityManager am =
                    (android.app.ActivityManager) getSystemService(ACTIVITY_SERVICE);
            if (am == null) return;

            java.util.List<android.app.ApplicationExitInfo> exits =
                    am.getHistoricalProcessExitReasons(getPackageName(), 0, 5);
            if (exits == null || exits.isEmpty()) return;

            android.app.ApplicationExitInfo newest = null;
            for (android.app.ApplicationExitInfo info : exits) {
                if (info == null) continue;
                if (newest == null || info.getTimestamp() > newest.getTimestamp()) {
                    newest = info;
                }
            }
            if (newest == null) return;

            o.put("previousExitReason", newest.getReason());
            o.put("previousExitReasonName", engineExitReasonName(newest.getReason()));
            o.put("lowMemoryKillReportSupported", lowMemoryKillReportSupported());
            o.put("previousExitStatus", newest.getStatus());
            o.put("previousExitImportance", newest.getImportance());
            String exitDescription = newest.getDescription();
            if (exitDescription != null && !exitDescription.trim().isEmpty()) {
                if (exitDescription.length() > 300) {
                    exitDescription = exitDescription.substring(0, 300);
                }
                o.put("previousExitDescription", exitDescription);
            }
            o.put("previousExitTimestampMs", newest.getTimestamp());
            o.put("previousExitAgeMs",
                    Math.max(0L, System.currentTimeMillis() - newest.getTimestamp()));
            o.put("previousExitPssKb", newest.getPss());
            o.put("previousExitRssKb", newest.getRss());

            byte[] summary = newest.getProcessStateSummary();
            if (summary != null && summary.length > 0) {
                o.put("previousExitState",
                        new String(summary, StandardCharsets.UTF_8));
            }
        } catch (Exception e) {
            android.util.Log.w(TAG, "Unable to query previous Engine exit info", e);
        }
    }

    private void appendEngineRuntimeState(org.json.JSONObject o) {
        try {
            android.app.ActivityManager.RunningAppProcessInfo process =
                    new android.app.ActivityManager.RunningAppProcessInfo();
            android.app.ActivityManager.getMyMemoryState(process);
            o.put("engineProcessImportanceAtHandshake", process.importance);
            o.put("engineTrimLevelAtHandshake", process.lastTrimLevel);
        } catch (Exception e) {
            android.util.Log.w(TAG, "Unable to query Engine process importance", e);
        }

        try {
            android.app.ActivityManager am =
                    (android.app.ActivityManager) getSystemService(ACTIVITY_SERVICE);
            if (am == null) return;
            android.app.ActivityManager.MemoryInfo memory =
                    new android.app.ActivityManager.MemoryInfo();
            am.getMemoryInfo(memory);
            o.put("systemLowMemoryAtHandshake", memory.lowMemory);
            o.put("systemAvailMemoryBytesAtHandshake", memory.availMem);
            o.put("systemTotalMemoryBytesAtHandshake", memory.totalMem);
            o.put("systemLowMemoryThresholdBytes", memory.threshold);
        } catch (Exception e) {
            android.util.Log.w(TAG, "Unable to query system memory state", e);
        }
    }

    private boolean engineSelfBackgroundRestricted() {
        if (android.os.Build.VERSION.SDK_INT < 28) return false;
        try {
            android.app.ActivityManager am =
                    (android.app.ActivityManager) getSystemService(ACTIVITY_SERVICE);
            return am != null && am.isBackgroundRestricted();
        } catch (RuntimeException e) {
            android.util.Log.w(TAG, "Unable to query Engine background restriction", e);
            return false;
        }
    }

    private Boolean engineSelfDozeExempt() {
        if (android.os.Build.VERSION.SDK_INT < 23) return null;
        try {
            android.os.PowerManager power =
                    (android.os.PowerManager) getSystemService(POWER_SERVICE);
            return power == null ? null
                    : power.isIgnoringBatteryOptimizations(getPackageName());
        } catch (RuntimeException e) {
            android.util.Log.w(TAG, "Unable to query Engine Doze exemption", e);
            return null;
        }
    }

    private int engineSelfStandbyBucket() {
        if (android.os.Build.VERSION.SDK_INT < 28) return -1;
        try {
            android.app.usage.UsageStatsManager usage =
                    (android.app.usage.UsageStatsManager)
                            getSystemService(USAGE_STATS_SERVICE);
            return usage == null ? -1 : usage.getAppStandbyBucket();
        } catch (RuntimeException e) {
            android.util.Log.w(TAG, "Unable to query Engine standby bucket", e);
            return -1;
        }
    }

    private void enforcePocketChirpCaller() {
        final int uid = Binder.getCallingUid();

        // Permit calls originating inside this engine process itself.
        if (uid == Process.myUid()) return;

        AppOpsManager appOps = (AppOpsManager) getSystemService(APP_OPS_SERVICE);
        if (appOps == null) {
            throw new SecurityException("Unable to verify PocketCHIRP caller");
        }

        try {
            appOps.checkPackage(uid, ALLOWED_CLIENT_PACKAGE);
        } catch (SecurityException e) {
            throw new SecurityException(
                    "CHIRP Engine rejected caller uid=" + uid +
                    "; only " + ALLOWED_CLIENT_PACKAGE + " is allowed",
                    e);
        }

        if (!ALLOWED_CLIENT_CERT_SHA256.isEmpty()) {
            verifyCallerSigningCertificate();
        }
    }

    @SuppressWarnings("deprecation")
    private void verifyCallerSigningCertificate() {
        try {
            android.content.pm.PackageManager pm = getPackageManager();
            android.content.pm.Signature[] sigs;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                android.content.pm.PackageInfo info = pm.getPackageInfo(
                        ALLOWED_CLIENT_PACKAGE,
                        android.content.pm.PackageManager.GET_SIGNING_CERTIFICATES);
                android.content.pm.SigningInfo signingInfo = info.signingInfo;
                if (signingInfo == null) {
                    throw new SecurityException("Missing PocketCHIRP signing info");
                }
                sigs = signingInfo.hasMultipleSigners()
                        ? signingInfo.getApkContentsSigners()
                        : signingInfo.getSigningCertificateHistory();
            } else {
                android.content.pm.PackageInfo info = pm.getPackageInfo(
                        ALLOWED_CLIENT_PACKAGE,
                        android.content.pm.PackageManager.GET_SIGNATURES);
                sigs = info.signatures;
            }
            if (sigs == null || sigs.length == 0) {
                throw new SecurityException("PocketCHIRP has no signing certificates");
            }
            for (android.content.pm.Signature sig : sigs) {
                String digest = sha256(sig.toByteArray());
                if (ALLOWED_CLIENT_CERT_SHA256.contains(digest)) {
                    return;
                }
            }
            throw new SecurityException(
                    "CHIRP Engine rejected caller: signing certificate not allowlisted");
        } catch (SecurityException e) {
            throw e;
        } catch (Exception e) {
            throw new SecurityException("Unable to verify PocketCHIRP signing certificate", e);
        }
    }

    private final IPocketChirpEngine.Stub binder = new IPocketChirpEngine.Stub() {
        @Override public int getPocketChirpApiVersion() {
            enforcePocketChirpCaller();
            return IPC_VERSION;
        }

        @Override public String getEngineHandshake(String clientSessionId, int clientMinIpc, int clientMaxIpc) {
            enforcePocketChirpCaller();
            if (clientSessionId == null || clientSessionId.trim().isEmpty()) {
                throw new IllegalArgumentException("clientSessionId is required");
            }
            if (clientMaxIpc < IPC_MIN_COMPAT_VERSION || clientMinIpc > IPC_VERSION) {
                throw new IllegalStateException("No compatible PocketCHIRP IPC version: client="
                        + clientMinIpc + ".." + clientMaxIpc + ", engine="
                        + IPC_MIN_COMPAT_VERSION + ".." + IPC_VERSION);
            }
            try {
                org.json.JSONObject o = new org.json.JSONObject();
                o.put("ready", true);
                o.put("engineInstanceId", engineInstanceId);
                o.put("enginePid", Process.myPid());
                o.put("ipcMin", IPC_MIN_COMPAT_VERSION);
                o.put("ipcMax", IPC_VERSION);
                o.put("clientSessionId", clientSessionId);
                o.put("androidApi", android.os.Build.VERSION.SDK_INT);
                o.put("androidRelease", android.os.Build.VERSION.RELEASE);
                o.put("engineBackgroundRestricted", engineSelfBackgroundRestricted());
                Boolean dozeExempt = engineSelfDozeExempt();
                if (dozeExempt == null) {
                    o.put("engineDozeExemptSelf", org.json.JSONObject.NULL);
                } else {
                    o.put("engineDozeExemptSelf", dozeExempt.booleanValue());
                }
                o.put("engineStandbyBucket", engineSelfStandbyBucket());
                o.put("engineCurrentProcessState", engineProcessState);
                o.put("engineLastObservedTrimLevel", engineLastTrimLevel);
                if (engineLastTrimElapsedMs > 0L) {
                    o.put("engineLastObservedTrimAgeMs",
                            Math.max(0L, android.os.SystemClock.elapsedRealtime()
                                    - engineLastTrimElapsedMs));
                } else {
                    o.put("engineLastObservedTrimAgeMs",
                            org.json.JSONObject.NULL);
                }
                appendEngineRuntimeState(o);
                appendPreviousEngineExitInfo(o);
                return o.toString();
            } catch (Exception e) {
                throw new IllegalStateException("Unable to build Engine handshake", e);
            }
        }

        @Override public String requestJson(String requestJson) {
            enforcePocketChirpCaller();
            return callString("pocketchirp_engine_request_json", requestJson);
        }

        @Override public ParcelFileDescriptor requestJsonStream(String requestJson) {
            enforcePocketChirpCaller();
            // LARGE-DOCUMENT IPC REGRESSION GUARD:
            // Never return radio documents or other bulk JSON as a Binder String.
            // Android's Binder transaction buffer is shared and finite; large
            // radios can exceed it even though the underlying radio read succeeds.
            String result = callString("pocketchirp_engine_request_json", requestJson);
            return fileForBytes(result.getBytes(StandardCharsets.UTF_8), true,
                    "pc-engine-json-", ".json");
        }

        @Override public ParcelFileDescriptor getWorkingImage() {
            enforcePocketChirpCaller();
            return fileForBytes(callBytes("get_last_image_bytes"), true,
                    "pc-engine-working-", ".img");
        }

        @Override public ParcelFileDescriptor loadImage(ParcelFileDescriptor image) {
            enforcePocketChirpCaller();
            // load_editor_image_bytes returns the complete neutral Radio Document.
            // Stream that document instead of returning it as a Binder String.
            String document = callString(
                    "load_editor_image_bytes", readAll(image, MAX_IMAGE_BYTES));
            return fileForBytes(document.getBytes(StandardCharsets.UTF_8), true,
                    "pc-engine-doc-", ".json");
        }

        @Override public ParcelFileDescriptor previewImageConversion(ParcelFileDescriptor image) {
            enforcePocketChirpCaller();
            String preview = callString(
                    "preview_image_conversion_bytes", readAll(image, MAX_IMAGE_BYTES));
            return fileForBytes(preview.getBytes(StandardCharsets.UTF_8), true,
                    "pc-engine-preview-", ".json");
        }

        @Override public String validateImage(ParcelFileDescriptor image) {
            enforcePocketChirpCaller();
            return callString("validate_current_image_bytes", readAll(image, MAX_IMAGE_BYTES));
        }

        @Override public String identifyImage(ParcelFileDescriptor image) {
            enforcePocketChirpCaller();
            return callString("identify_image_bytes_json", readAll(image, MAX_IMAGE_BYTES));
        }

        @Override public String imageCompatibility(ParcelFileDescriptor image) {
            enforcePocketChirpCaller();
            return callString("image_compatibility_bytes_json", readAll(image, MAX_IMAGE_BYTES));
        }

        @Override public ParcelFileDescriptor materializeEditorEdits(
                ParcelFileDescriptor baseImage, ParcelFileDescriptor editBundle) {
            enforcePocketChirpCaller();
            // Local PocketCHIRP edits cross the process boundary only at an
            // explicit materialization point (Save / Write / driver operation).
            // Both payloads use file descriptors so Binder never carries the
            // potentially-large editor state or image inline.
            byte[] base = readAll(baseImage, MAX_IMAGE_BYTES);
            byte[] edits = readAll(editBundle, MAX_EDIT_BUNDLE_BYTES);
            android.util.Log.i(TAG, "MATERIALIZE FD IN: base=" + base.length
                    + " edits=" + edits.length);
            byte[] materialized = callBytes("materialize_editor_edits_bytes", base, edits);
            boolean usedBase64InteropFallback = false;

            // MATERIALIZATION IPC REGRESSION GUARD:
            // A valid base image can never legitimately materialize to zero bytes.
            // callBytes historically mapped a null Chaquopy byte[] conversion to an
            // empty Java array, hiding the distinction between an engine result and
            // an interop conversion failure. Retry through a string-only base64
            // boundary before failing closed. This fallback never touches radio I/O.
            if (materialized.length == 0 && base.length != 0) {
                String encoded = callString("materialize_editor_edits_b64", base, edits);
                if (encoded != null && !encoded.isEmpty()) {
                    materialized = Base64.decode(encoded, Base64.DEFAULT);
                    usedBase64InteropFallback = materialized.length > 0;
                }
            }
            if (materialized.length == 0) {
                throw new IllegalStateException(
                        "CHIRP Engine materialized an empty image from a non-empty base image");
            }
            android.util.Log.i(TAG, "MATERIALIZE FD OUT: result=" + materialized.length
                    + " pythonInteropFallback=" + usedBase64InteropFallback);
            return fileForBytes(materialized, false,
                    "pc-engine-materialized-", ".img");
        }

        @Override public String registerCustomDriver(ParcelFileDescriptor source, String filename,
                                                     boolean selectLoaded, String sha256) {
            enforcePocketChirpCaller();
            byte[] bytes = readAll(source, MAX_DRIVER_BYTES);
            String expected = sha256 == null ? "" : sha256.trim().toLowerCase(Locale.US);
            String actual = sha256(bytes);
            if (!expected.isEmpty() && !expected.equals(actual)) {
                throw new IllegalArgumentException("Custom driver SHA-256 mismatch");
            }
            String text = new String(bytes, StandardCharsets.UTF_8);
            return callString("load_custom_driver_source_json", text, filename, selectLoaded, actual);
        }

        @Override public String getBleDriverFacts() {
            enforcePocketChirpCaller();
            return callString("selected_ble_driver_facts_json");
        }

        @Override public String autoProbe(IPocketChirpTransport transport, String transportKind) {
            enforcePocketChirpCaller();
            beginForegroundRadioOperation("Radio probe");
            setEngineProcessStateSummary("AUTOPROBE");
            try {
                return callString("radio_auto_probe_json", proxy(transport), transportKind);
            } finally {
                setEngineProcessStateSummary("READY");
                endForegroundRadioOperation("Radio probe");
            }
        }

        @Override public String downloadRadioOnce(IPocketChirpTransport transport, int attempt,
                                                  String transportKind) {
            enforcePocketChirpCaller();
            beginForegroundRadioOperation("Radio read");
            setEngineProcessStateSummary("READ");
            try {
                return callString("download_selected_editor_once_result_json",
                        proxy(transport), attempt, transportKind);
            } finally {
                setEngineProcessStateSummary("READY");
                endForegroundRadioOperation("Radio read");
            }
        }

        @Override public ParcelFileDescriptor backupRadioOnce(IPocketChirpTransport transport) {
            enforcePocketChirpCaller();
            beginForegroundRadioOperation("Radio backup");
            setEngineProcessStateSummary("BACKUP");
            try {
                return fileForBytes(
                        callBytes("backup_connected_radio_once_bytes", proxy(transport)),
                        true, "pc-engine-backup-", ".img");
            } finally {
                setEngineProcessStateSummary("READY");
                endForegroundRadioOperation("Radio backup");
            }
        }

        @Override public String writeRadioOnce(IPocketChirpTransport transport,
                                               ParcelFileDescriptor image,
                                               String transportContextJson) {
            enforcePocketChirpCaller();
            byte[] materializedImage = readAll(image, MAX_IMAGE_BYTES);
            beginForegroundRadioOperation("Radio write");
            setEngineProcessStateSummary("WRITE");
            try {
                return callString("controlled_write_current_once_bytes", proxy(transport),
                        materializedImage, transportContextJson);
            } finally {
                setEngineProcessStateSummary("READY");
                endForegroundRadioOperation("Radio write");
            }
        }
    };

    @Override public IBinder onBind(Intent intent) {
        android.util.Log.i(TAG, "Engine bound action="
                + (intent == null ? "" : String.valueOf(intent.getAction()))
                + " pid=" + Process.myPid());
        return binder;
    }

    @Override public boolean onUnbind(Intent intent) {
        setEngineProcessStateSummary("UNBOUND");
        android.util.Log.i(TAG, "Engine clean unbind action="
                + (intent == null ? "" : String.valueOf(intent.getAction()))
                + " pid=" + Process.myPid());
        return super.onUnbind(intent);
    }

    private PocketChirpBinderTransportProxy proxy(IPocketChirpTransport transport) {
        return new PocketChirpBinderTransportProxy(transport);
    }

    private PyObject bridge() {
        return Python.getInstance().getModule("bridge");
    }

    private String callString(String name, Object... args) {
        synchronized (engineCallLock) {
            try {
                PyObject out = bridge().callAttr(name, args);
                if (out == null) {
                    throw new IllegalStateException(
                            name + " returned null from Python bridge");
                }
                return out.toString();
            } catch (RuntimeException e) {
                throw e;
            } catch (Exception e) {
                throw new IllegalStateException(name + " failed: " + e, e);
            }
        }
    }

    private byte[] callBytes(String name, Object... args) {
        synchronized (engineCallLock) {
            PyObject out = bridge().callAttr(name, args);
            byte[] bytes = out == null ? null : out.toJava(byte[].class);
            return bytes == null ? new byte[0] : bytes;
        }
    }

    private static byte[] readAll(ParcelFileDescriptor pfd, int maxBytes) {
        if (pfd == null) return new byte[0];
        try (ParcelFileDescriptor closeable = pfd;
             InputStream in = new FileInputStream(closeable.getFileDescriptor());
             ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[16384];
            int total = 0;
            int n;
            while ((n = in.read(buffer)) > 0) {
                total += n;
                if (total > maxBytes) {
                    throw new IllegalArgumentException("Input exceeds engine size limit");
                }
                out.write(buffer, 0, n);
            }
            return out.toByteArray();
        } catch (Exception e) {
            throw new IllegalStateException(
                    "Could not read engine input stream: " + e.getMessage(), e);
        }
    }

    /**
     * Return payload bytes through a synchronous file-backed PFD.
     *
     * Unlike pipeForBytes(), this does not depend on an asynchronous writer
     * thread after the Binder method returns, so writer errors are never
     * swallowed and cannot silently truncate images or JSON documents.
     */
    private ParcelFileDescriptor fileForBytes(byte[] bytes, boolean allowEmpty,
                                              String prefix, String suffix) {
        byte[] data = bytes == null ? new byte[0] : bytes;
        if (!allowEmpty && data.length == 0) {
            throw new IllegalStateException(
                    "Cannot return an empty materialized image");
        }

        File temp = null;
        try {
            temp = File.createTempFile(prefix, suffix, getCacheDir());
            try (FileOutputStream out = new FileOutputStream(temp)) {
                if (data.length > 0) {
                    out.write(data);
                }
                out.flush();
                out.getFD().sync();
            }

            ParcelFileDescriptor pfd = ParcelFileDescriptor.open(
                    temp, ParcelFileDescriptor.MODE_READ_ONLY);
            // A freshly opened MODE_READ_ONLY descriptor starts at byte 0.
            // No explicit seek is necessary (or valid on ParcelFileDescriptor).
            long statSize = pfd.getStatSize();
            if (statSize >= 0 && statSize != data.length) {
                pfd.close();
                throw new IllegalStateException(
                        "Output descriptor size mismatch: expected="
                                + data.length + " actual=" + statSize);
            }

            // Android/Linux keeps the opened descriptor valid after unlink.
            // If unlink fails, leaving one cache file is preferable to losing
            // the payload; Android may reclaim cache files later.
            //noinspection ResultOfMethodCallIgnored
            temp.delete();
            return pfd;
        } catch (Exception e) {
            if (temp != null) {
                //noinspection ResultOfMethodCallIgnored
                temp.delete();
            }
            throw new IllegalStateException(
                    "Could not create engine output descriptor", e);
        }
    }

    private static String sha256(byte[] bytes) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] hash = md.digest(bytes == null ? new byte[0] : bytes);
            StringBuilder out = new StringBuilder(hash.length * 2);
            for (byte b : hash) {
                out.append(String.format(Locale.US, "%02x", b & 0xff));
            }
            return out.toString();
        } catch (Exception e) {
            throw new IllegalStateException("SHA-256 unavailable", e);
        }
    }
}
