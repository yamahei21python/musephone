package jp.yamahei.musewatch;

import android.app.Notification;
import android.os.Bundle;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;

import java.io.File;
import java.io.FileWriter;

/** Museアプリ(com.facebook.aura)の通知だけを notifications.jsonl に追記する。 */
public class MuseNotificationListener extends NotificationListenerService {

    @Override
    public void onNotificationPosted(StatusBarNotification sbn) {
        if (!"com.facebook.aura".equals(sbn.getPackageName())) return;
        Notification n = sbn.getNotification();
        Bundle ex = n.extras;
        String title = str(ex, Notification.EXTRA_TITLE);
        String text = str(ex, Notification.EXTRA_TEXT);
        String big = str(ex, Notification.EXTRA_BIG_TEXT);
        String sub = str(ex, Notification.EXTRA_SUB_TEXT);
        String channel = n.getChannelId();
        String line = "{\"ts\":" + sbn.getPostTime()
                + ",\"channel\":" + q(channel)
                + ",\"title\":" + q(title)
                + ",\"text\":" + q(text)
                + ",\"big\":" + q(big)
                + ",\"sub\":" + q(sub)
                + ",\"id\":" + sbn.getId()
                + "}\n";
        try {
            File dir = getExternalFilesDir(null);
            if (dir == null) return;
            FileWriter w = new FileWriter(new File(dir, "notifications.jsonl"), true);
            w.write(line);
            w.close();
        } catch (Exception ignored) {
        }
    }

    private static String str(Bundle ex, String key) {
        if (ex == null) return "";
        CharSequence cs = ex.getCharSequence(key);
        return cs == null ? "" : cs.toString();
    }

    private static String q(String s) {
        if (s == null) s = "";
        StringBuilder b = new StringBuilder("\"");
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '"' || c == '\\') b.append('\\').append(c);
            else if (c == '\n') b.append("\\n");
            else if (c == '\r') b.append("\\r");
            else if (c == '\t') b.append("\\t");
            else if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
            else b.append(c);
        }
        return b.append('"').toString();
    }
}
