package jp.yamahei.musewatch;

import android.app.Activity;
import android.content.ComponentName;
import android.content.Intent;
import android.os.Bundle;
import android.provider.Settings;
import android.text.TextUtils;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

public class MainActivity extends Activity {
    private TextView statusView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (16 * getResources().getDisplayMetrics().density);
        layout.setPadding(pad, pad, pad, pad);

        TextView title = new TextView(this);
        title.setText("Muse Watch\nMuseアプリの生成状態を state.json に書き出します。外部送信はしません。");
        title.setTextSize(16);
        layout.addView(title);

        Button settingsButton = new Button(this);
        settingsButton.setText("アクセシビリティ設定を開く");
        settingsButton.setOnClickListener(new android.view.View.OnClickListener() {
            @Override public void onClick(android.view.View v) {
                startActivity(new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS));
            }
        });
        layout.addView(settingsButton);

        Button refreshButton = new Button(this);
        refreshButton.setText("状態を再表示");
        refreshButton.setOnClickListener(new android.view.View.OnClickListener() {
            @Override public void onClick(android.view.View v) { refresh(); }
        });
        layout.addView(refreshButton);

        statusView = new TextView(this);
        statusView.setTextSize(13);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(statusView);
        layout.addView(scroll);
        setContentView(layout);
    }

    @Override
    protected void onResume() {
        super.onResume();
        refresh();
    }

    private void refresh() {
        StringBuilder sb = new StringBuilder();
        sb.append("サービス有効: ").append(isServiceEnabled() ? "はい" : "いいえ").append("\n\n");
        File dir = getExternalFilesDir(null);
        File state = dir == null ? null : new File(dir, "state.json");
        sb.append("state.json: ").append(state == null ? "(取得不可)" : state.getAbsolutePath()).append("\n\n");
        if (state != null && state.exists()) {
            try {
                sb.append(new String(Files.readAllBytes(state.toPath()),
                        StandardCharsets.UTF_8));
            } catch (Exception e) {
                sb.append("(読み取り失敗: ").append(e.getMessage()).append(")");
            }
        } else {
            sb.append("(まだ書き出されていません。サービスを有効化し、Museアプリを開いてください)");
        }
        statusView.setText(sb.toString());
    }

    private boolean isServiceEnabled() {
        String enabled = Settings.Secure.getString(
                getContentResolver(), Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES);
        if (TextUtils.isEmpty(enabled)) return false;
        ComponentName me = new ComponentName(this, MuseWatchService.class);
        for (String part : enabled.split(":")) {
            ComponentName cn = ComponentName.unflattenFromString(part);
            if (me.equals(cn)) return true;
        }
        return false;
    }
}
