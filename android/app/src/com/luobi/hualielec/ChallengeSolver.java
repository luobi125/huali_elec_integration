package com.luobi.hualielec;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.webkit.CookieManager;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

/**
 * 长亭雷池 SafeLine（.safeline）的人机验证求解器。
 *
 * <p>平台前面挂了 SafeLine WAF：任何请求都会先收到 HTTP 468 的挑战页，
 * 页面里的 challenge.js 会做两件事——
 * ① 用 FingerprintJS 采集 canvas/WebGL/Audio 指纹；
 * ② 用 calc.wasm 跑一个 PoW；
 * 然后拿这两样去 /challenge/v2/api/verify 换回一个 JWT，写进 cookie
 * {@code sl-challenge-jwt}，reload 之后才真正放行。
 *
 * <p>指纹必须是真浏览器产生的，所以这里用离屏 WebView 跑一遍原生挑战页。
 * 注意：不要用 Playwright/CDP 之类的调试器去驱动它——challenge.js 里有
 * {@code (function(){}).constructor("debugger")()} 的反调试计时检测，
 * 一旦被 CDP 挂上就会无限 reload（页面提示「当前环境正在被调试」）。
 * WebView 没有调试器，天然安全。
 *
 * <p>踩过的坑：
 * ① WebView 必须在 <b>UI 线程</b>创建——MIUI 的 content-catcher SDK 会
 *    在 WebView 构造时调用 {@code addJavascriptInterface()}，那个 API 只能在
 *    UI 线程调，后台线程建 WebView 会抛
 *    {@code IllegalStateException: Calling methods on another thread}，
 *    结果挑战页根本没跑起来。
 * ② SafeLine 有两套放行凭据：{@code sl-challenge-jwt}（人机验证换来的）和
 *    {@code sl_jwt_session}+{@code sl_jwt_sign}（已建立会话的），两种都要认。
 * ③ 拿到的 cookie 必须<b>真实请求验证</b>一下才算数（JWT 十几分钟就会失效）。
 *
 * <p>拿到的 {@code sl-challenge-jwt} 不绑 IP、不绑 TLS 指纹，
 * 可以直接交给普通 HTTP 客户端（HttpURLConnection）使用。
 */
final class ChallengeSolver {

    private static final String TAG = "HualiElec";
    /** 人机验证换来的 JWT。 */
    private static final String COOKIE_JWT = "sl-challenge-jwt";
    /** 会话态放行凭据。 */
    private static final String COOKIE_SESSION = "sl_jwt_session";
    /** 挑战整体超时（含 PoW 计算时间）。 */
    private static final int TIMEOUT_SEC = 45;

    private ChallengeSolver() {
    }

    /**
     * 跑一次挑战，返回放行 cookie 串；失败返回 null。
     *
     * @param appCtx 应用上下文
     * @param url    任意一个受保护的页面地址（用来触发挑战并取 cookie）
     */
    static synchronized String solve(Context appCtx, final String url) {
        if (appCtx == null) {
            return null;
        }
        final Context ctx = appCtx.getApplicationContext();
        final Handler main = new Handler(Looper.getMainLooper());
        final AtomicReference<WebView> viewRef = new AtomicReference<WebView>(null);
        final AtomicReference<String> cookie = new AtomicReference<String>(null);
        final AtomicReference<String> error = new AtomicReference<String>(null);

        // 1) WebView 必须在 UI 线程创建并加载
        main.post(new Runnable() {
            @Override
            public void run() {
                try {
                    WebView wv = new WebView(ctx);
                    WebSettings s = wv.getSettings();
                    s.setJavaScriptEnabled(true);
                    s.setDomStorageEnabled(true);
                    s.setUserAgentString(HualiApi.UA);
                    s.setCacheMode(WebSettings.LOAD_NO_CACHE);
                    s.setSupportMultipleWindows(false);
                    s.setJavaScriptCanOpenWindowsAutomatically(false);
                    CookieManager cm = CookieManager.getInstance();
                    cm.setAcceptCookie(true);
                    cm.setAcceptThirdPartyCookies(wv, true);
                    cm.removeAllCookies(null);
                    cm.removeSessionCookies(null);
                    wv.setWebViewClient(new WebViewClient());
                    viewRef.set(wv);
                    wv.loadUrl(url);
                } catch (Throwable t) {
                    error.set(String.valueOf(t));
                    Log.w(TAG, "SafeLine: 创建 WebView 失败", t);
                }
            }
        });

        // 2) 后台线程轮询 cookie（CookieManager 是 binder 调用，任意线程可用）
        CookieManager cm = CookieManager.getInstance();
        cm.setAcceptCookie(true);
        long deadline = System.currentTimeMillis() + TIMEOUT_SEC * 1000L;
        while (System.currentTimeMillis() < deadline) {
            String ck = null;
            try {
                ck = cm.getCookie(url);
            } catch (Throwable ignored) {
                // ignore
            }
            if (ck != null && (ck.indexOf(COOKIE_JWT + "=") >= 0
                    || ck.indexOf(COOKIE_SESSION + "=") >= 0)) {
                if (validCookie(ck)) {
                    cookie.set(ck);
                    break;
                }
                Log.i(TAG, "SafeLine: 拿到的 cookie 还没通过验证，继续等");
            }
            try {
                Thread.sleep(1000);
            } catch (InterruptedException ie) {
                Thread.currentThread().interrupt();
                break;
            }
        }

        // 3) UI 线程销毁 WebView
        main.post(new Runnable() {
            @Override
            public void run() {
                WebView wv = viewRef.get();
                if (wv != null) {
                    try {
                        wv.stopLoading();
                        wv.destroy();
                    } catch (Throwable ignored) {
                        // ignore
                    }
                }
            }
        });

        String ck = cookie.get();
        if (ck == null) {
            Log.w(TAG, "SafeLine 挑战未通过"
                    + (error.get() == null ? "" : ": " + error.get()));
        } else {
            Log.i(TAG, "SafeLine 挑战通过，已拿到放行 cookie");
        }
        return ck;
    }

    /** 用这个 cookie 真打一次接口，看会不会还被挑战。 */
    private static boolean validCookie(String cookie) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(
                    "https://dbwx.hlsywy.com/Web/MWeb/index.aspx?memid=208"
                            + "&openid=probe&operatorcode=ZCSSDB").openConnection();
            c.setConnectTimeout(10000);
            c.setReadTimeout(15000);
            c.setRequestProperty("User-Agent", HualiApi.UA);
            c.setRequestProperty("Cookie", cookie);
            int code = c.getResponseCode();
            InputStream is = code >= 400 ? c.getErrorStream() : c.getInputStream();
            String body = readAll(is);
            return code != 468 && body != null && body.indexOf(".safeline") < 0;
        } catch (Throwable t) {
            Log.w(TAG, "SafeLine: 验证 cookie 失败 " + t);
            return false;
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }

    private static String readAll(InputStream is) {
        if (is == null) {
            return "";
        }
        try {
            java.io.BufferedReader br = new java.io.BufferedReader(
                    new java.io.InputStreamReader(is, "UTF-8"));
            StringBuilder sb = new StringBuilder();
            String line;
            while ((line = br.readLine()) != null) {
                sb.append(line).append('\n');
            }
            br.close();
            return sb.toString();
        } catch (Exception e) {
            return "";
        }
    }
}
