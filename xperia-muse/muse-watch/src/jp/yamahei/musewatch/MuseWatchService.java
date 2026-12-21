package jp.yamahei.musewatch;

import android.accessibilityservice.AccessibilityService;
import android.graphics.Rect;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Museアプリ (com.facebook.aura) の画面変化を監視し、状態を
 * getExternalFilesDir(null)/state.json へ原子的に書き出す。
 * 外部送信は一切しない。
 */
public class MuseWatchService extends AccessibilityService {
    private static final String TARGET_PACKAGE = "com.facebook.aura";
    private static final String STOP_DESC = "生成を停止";
    private static final long THROTTLE_MS = 500;

    private long lastWriteMs = 0;

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        if (event == null) return;
        long now = System.currentTimeMillis();
        if (now - lastWriteMs < THROTTLE_MS) return;
        lastWriteMs = now;

        CharSequence pkg = event.getPackageName();
        if (pkg == null || !TARGET_PACKAGE.contentEquals(pkg)) {
            writeState(false, false, new ArrayList<>(), new LinkedHashSet<>());
            return;
        }
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null) return;
        try {
            Scan scan = new Scan();
            traverse(root, scan);
            boolean spinner = false;
            for (int count : scan.spinnerRows.values()) {
                if (count >= 3) { spinner = true; break; }
            }
            writeState(scan.generating, spinner, scan.texts, scan.descs);
        } finally {
            root.recycle();
        }
    }

    @Override
    public void onInterrupt() {
        writeState(false, false, new ArrayList<>(), new LinkedHashSet<>());
    }

    private static class Scan {
        boolean generating = false;
        final List<String> texts = new ArrayList<>();
        final Set<String> descs = new LinkedHashSet<>();
        final Map<Integer, Integer> spinnerRows = new HashMap<>();
    }

    private void traverse(AccessibilityNodeInfo node, Scan scan) {
        if (node == null) return;
        CharSequence text = node.getText();
        CharSequence desc = node.getContentDescription();
        if (text != null && text.length() > 0 && scan.texts.size() < 30) {
            scan.texts.add(text.toString());
        }
        if (desc != null && desc.length() > 0) {
            scan.descs.add(desc.toString());
            if (STOP_DESC.contentEquals(desc)) scan.generating = true;
        }
        // くるくる: 空desc・空text・90x90・x<200・y>200 のViewが同一yに3枚以上
        if ((desc == null || desc.length() == 0)
                && (text == null || text.length() == 0)) {
            Rect r = new Rect();
            node.getBoundsInScreen(r);
            if (r.width() == 90 && r.height() == 90 && r.left < 200 && r.top > 200) {
                Integer c = scan.spinnerRows.get(r.top);
                scan.spinnerRows.put(r.top, c == null ? 1 : c + 1);
            }
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                traverse(child, scan);
                child.recycle();
            }
        }
    }

    private void writeState(boolean generating, boolean spinner,
                            List<String> texts, Set<String> descs) {
        try {
            JSONObject obj = new JSONObject();
            obj.put("ts", System.currentTimeMillis());
            obj.put("generating", generating);
            obj.put("spinner", spinner);
            obj.put("texts", new JSONArray(texts));
            obj.put("descs", new JSONArray(new ArrayList<>(descs)));
            File dir = getExternalFilesDir(null);
            if (dir == null) return;
            File tmp = new File(dir, "state.json.tmp");
            File dst = new File(dir, "state.json");
            try (FileOutputStream out = new FileOutputStream(tmp)) {
                out.write(obj.toString().getBytes(StandardCharsets.UTF_8));
            }
            if (!tmp.renameTo(dst)) {
                // rename失敗時は直接書く (同一ファイルシステム内では通常起きない)
                try (FileOutputStream out = new FileOutputStream(dst)) {
                    out.write(obj.toString().getBytes(StandardCharsets.UTF_8));
                }
                tmp.delete();
            }
        } catch (Exception ignored) {
            // 状態書き出し失敗でサービスを落とさない
        }
    }
}
