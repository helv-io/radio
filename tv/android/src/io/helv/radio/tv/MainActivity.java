package io.helv.radio.tv;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.webkit.WebResourceResponse;
import android.view.KeyEvent;
import android.view.View;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.ValueCallback;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;

/**
 * Fullscreen WebView wrapper for helv.io Radio on Android TV.
 * D-pad handling, focus styling and media keys come from assets/tv-nav.js,
 * which is injected into every page (Radio, the login page and Authelia).
 */
public class MainActivity extends Activity {
    static final String HOME = "https://radio.helv.io/";
    static final String RADIO_HOST = "radio.helv.io";

    private WebView web;
    private String navJs = "";
    private boolean loadFailed = false;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        navJs = readAsset("tv-nav.js");
        // Lets adb inspect the WebView (chrome://inspect) on a debuggable build only.
        if ((getApplicationInfo().flags & android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0) {
            WebView.setWebContentsDebuggingEnabled(true);
        }

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#0A0E1A"));
        web = new WebView(this);
        web.setBackgroundColor(Color.parseColor("#0A0E1A"));
        root.addView(web, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
        setContentView(root);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setSupportMultipleWindows(false);
        s.setUserAgentString(s.getUserAgentString() + " RadioTV/1.0");

        CookieManager cm = CookieManager.getInstance();
        cm.setAcceptCookie(true);
        cm.setAcceptThirdPartyCookies(web, true);

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest req) {
                Uri u = req.getUrl();
                String scheme = u.getScheme() == null ? "" : u.getScheme();
                if (scheme.equals("https") || scheme.equals("http")) return false;
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, u));
                } catch (ActivityNotFoundException ignored) {
                }
                return true;
            }

            @Override
            public void onPageStarted(WebView v, String url, Bitmap favicon) {
                loadFailed = false;
            }

            @Override
            public void onPageFinished(WebView v, String url) {
                if (!loadFailed && url != null && url.startsWith(HOME)) { retries = 0; retryHandler.removeCallbacks(retryRun); }
                inject();
                CookieManager.getInstance().flush();
            }


            @Override
            public void onReceivedError(WebView v, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) {
                    scheduleRetry(err.getDescription() == null ? "Network error" : err.getDescription().toString());
                }
            }

            // A 404 or 5xx page (for example while the server restarts on a deploy) is not a network error,
            // so it arrives here instead. Retry it the same way rather than leaving the error page up.
            @Override
            public void onReceivedHttpError(WebView v, WebResourceRequest req, WebResourceResponse resp) {
                if (req.isForMainFrame() && (resp.getStatusCode() == 404 || resp.getStatusCode() >= 500)) {
                    scheduleRetry("HTTP " + resp.getStatusCode());
                }
            }
        });
        web.setWebChromeClient(new WebChromeClient());
        web.setFocusable(true);
        web.setFocusableInTouchMode(true);
        web.requestFocus();

        if (state == null || web.restoreState(state) == null) {
            web.loadUrl(HOME);
        }
        hideSystemBars();
    }

    private void inject() {
        if (!navJs.isEmpty()) web.evaluateJavascript(navJs, null);
    }

    private final Handler retryHandler = new Handler(Looper.getMainLooper());
    private int retries = 0;
    private String lastError = "";
    private final Runnable retryRun = new Runnable() {
        @Override
        public void run() {
            if (loadFailed) web.loadUrl(HOME);
        }
    };

    // Show a waiting page and try Radio again with backoff: 2 s, 4 s, 8 s, 16 s, then every 30 s.
    private void scheduleRetry(String why) {
        loadFailed = true;
        lastError = why;
        long delay = Math.min(30000L, 2000L << Math.min(retries, 4));
        retries++;
        showOffline(why, delay / 1000);
        retryHandler.removeCallbacks(retryRun);
        retryHandler.postDelayed(retryRun, delay);
    }

    private void showOffline(String why, long secs) {
        String html = "<html><body style='background:#0A0E1A;color:#F7EFE6;font-family:sans-serif;"
                + "display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center'>"
                + "<div><h1 style='font-weight:500'>Radio isn't reachable right now</h1><p>" + escape(why)
                + "</p><p>Trying again in " + secs + " s. Press OK to try now.</p></div></body></html>";
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
    }

    private void showOffline(String why) {
        String html = "<html><body style='background:#0A0E1A;color:#F7EFE6;font-family:sans-serif;"
                + "display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center'>"
                + "<div><h1 style='font-weight:500'>Radio isn't reachable</h1><p>" + escape(why)
                + "</p><p>Press OK to try again.</p></div></body></html>";
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
    }

    private static String escape(String s) {
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;");
    }

    private String readAsset(String name) {
        try (InputStream in = getAssets().open(name)) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            return out.toString("UTF-8");
        } catch (Exception e) {
            return "";
        }
    }

    private void hideSystemBars() {
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                        | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) hideSystemBars();
    }

    private static boolean isMediaKey(int code) {
        switch (code) {
            case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE:
            case KeyEvent.KEYCODE_MEDIA_PLAY:
            case KeyEvent.KEYCODE_MEDIA_PAUSE:
            case KeyEvent.KEYCODE_MEDIA_STOP:
            case KeyEvent.KEYCODE_MEDIA_NEXT:
            case KeyEvent.KEYCODE_MEDIA_PREVIOUS:
            case KeyEvent.KEYCODE_MEDIA_FAST_FORWARD:
            case KeyEvent.KEYCODE_MEDIA_REWIND:
                return true;
            default:
                return false;
        }
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        int code = event.getKeyCode();
        if (loadFailed && (code == KeyEvent.KEYCODE_DPAD_CENTER || code == KeyEvent.KEYCODE_ENTER)) {
            if (event.getAction() == KeyEvent.ACTION_UP) {
                loadFailed = false;
                web.loadUrl(HOME);
            }
            return true;
        }
        if (isMediaKey(code)) {
            // Send media keys to the page as keyboard events the injected script understands.
            KeyEvent e = new KeyEvent(event.getDownTime(), event.getEventTime(), event.getAction(),
                    code, event.getRepeatCount(), event.getMetaState(), event.getDeviceId(),
                    event.getScanCode(), event.getFlags());
            web.dispatchKeyEvent(e);
            return true;
        }
        if (code == KeyEvent.KEYCODE_BACK) {
            if (event.getAction() == KeyEvent.ACTION_UP && !event.isCanceled()) onBack();
            return true;
        }
        return super.dispatchKeyEvent(event);
    }

    private void onBack() {
        if (loadFailed) {
            finish();
            return;
        }
        inject();
        web.evaluateJavascript(
                "(window.__radioTv && window.__radioTv.back) ? window.__radioTv.back() : 'none'",
                new ValueCallback<String>() {
                    @Override
                    public void onReceiveValue(String value) {
                        if (value != null && value.contains("handled")) return;
                        if (web.canGoBack()) {
                            web.goBack();
                            return;
                        }
                        Uri u = web.getUrl() == null ? null : Uri.parse(web.getUrl());
                        if (u != null && RADIO_HOST.equals(u.getHost()) && !"/".equals(u.getPath())
                                && u.getPath() != null && !u.getPath().isEmpty()) {
                            web.loadUrl(HOME);
                            return;
                        }
                        finish();
                    }
                });
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onPause() {
        CookieManager.getInstance().flush();
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
    }

    @Override
    protected void onDestroy() {
        CookieManager.getInstance().flush();
        web.destroy();
        super.onDestroy();
    }
}
