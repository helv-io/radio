# Radio TV wrappers

Fullscreen wrappers that show https://radio.helv.io on a TV.

- `android/`: Android TV APK (`io.helv.radio.tv`), a WebView with a leanback launcher
  banner and icon. Build with `android/build.sh` (Android SDK + JDK 17+, no Gradle).
  Set `KEYSTORE`, `KS_PASS` and `KEY_ALIAS` to sign; without them it is debug-signed.
  `DEBUGGABLE=1` builds a debuggable APK whose WebView adb can inspect.
- `webos/`: webOS web app (`io.helv.radio`) plus the JS service `io.helv.radio.service`.
  Build the ipk with `webos/package.sh`. The service runs a loopback reverse proxy on
  127.0.0.1:47831 that forwards to radio.helv.io (and `/__a/` to the sign-in host) and
  adds the remote-control script to every HTML page. After installing, run
  `service/elevate-service` once so the service may listen on the port.
- `android/assets/tv-nav.js`: shared remote-control script. D-pad moves focus spatially,
  the focused item gets a visible ring, OK clicks it, Back closes a dialog or goes back,
  and media keys map to play/pause, next and previous. It also zooms pages out when the
  CSS viewport is smaller than 1280x720, so pages fit with an overscan margin. Radio's own pages bring their own TV
  experience (`app/static/tv.js`) and set `window.__radioTv` first, so this script only runs on the sign-in pages.
  The webOS package copies it from the Android assets at build time.
