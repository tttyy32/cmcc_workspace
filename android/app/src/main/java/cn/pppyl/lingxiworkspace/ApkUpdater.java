package cn.pppyl.lingxiworkspace;

import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import androidx.core.content.FileProvider;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;

/** Download a release APK into cache and start the system installer (auto update). */
public final class ApkUpdater {
    private ApkUpdater() {}

    public static boolean downloadAndInstall(Context context, String url, String name) {
        if (context == null || url == null || !url.startsWith("https://") || name == null
                || name.contains("/") || name.contains("..") || !name.endsWith(".apk")) {
            return false;
        }
        new Thread(() -> {
            try {
                if (android.os.Build.VERSION.SDK_INT >= 26
                        && !context.getPackageManager().canRequestPackageInstalls()) {
                    Intent settings = new Intent(android.provider.Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                            Uri.parse("package:" + context.getPackageName()))
                            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    context.startActivity(settings);
                    return;
                }
                File dir = new File(context.getCacheDir(), "apk");
                if (!dir.exists()) dir.mkdirs();
                File out = new File(dir, name);
                HttpURLConnection conn = (HttpURLConnection) new URL(url).openConnection();
                conn.setInstanceFollowRedirects(true);
                conn.setConnectTimeout(20000);
                conn.setReadTimeout(60000);
                try (InputStream in = conn.getInputStream();
                     FileOutputStream fos = new FileOutputStream(out)) {
                    byte[] buf = new byte[65536];
                    int n;
                    while ((n = in.read(buf)) > 0) fos.write(buf, 0, n);
                }
                Uri uri = FileProvider.getUriForFile(context, context.getPackageName() + ".fileprovider", out);
                Intent it = new Intent(Intent.ACTION_VIEW)
                        .setDataAndType(uri, "application/vnd.android.package-archive")
                        .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                context.startActivity(it);
            } catch (Throwable error) {
                android.util.Log.w("LingxiUpdate", "APK download/install failed", error);
            }
        }, "lingxi-update").start();
        return true;
    }
}
