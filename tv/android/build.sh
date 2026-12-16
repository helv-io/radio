#!/bin/sh
# Build the Radio Android TV APK without Gradle: aapt2 -> javac -> d8 -> zipalign -> apksigner.
# Needs an Android SDK (ANDROID_HOME, default ~/android-sdk) with build-tools and a platform, and a JDK 17+.
# Signing: set KEYSTORE, KS_PASS, KEY_ALIAS (and optional KEY_PASS) to sign a release build.
# Without KEYSTORE the APK is signed with a throwaway debug key, which is fine for testing only.
set -eu
cd "$(dirname "$0")"
SDK="${ANDROID_HOME:-$HOME/android-sdk}"
BT="${BUILD_TOOLS:-$(ls -d "$SDK"/build-tools/* | sort -V | tail -1)}"
PLATFORM="${PLATFORM:-$(ls -d "$SDK"/platforms/android-* | sort -V | tail -1)}"
ANDROID_JAR="$PLATFORM/android.jar"
OUT=dist
rm -rf build "$OUT"
mkdir -p build/res build/gen build/classes build/dex "$OUT"

"$BT/aapt2" compile --dir res -o build/res.zip
DBG=""
[ -n "${DEBUGGABLE:-}" ] && DBG="--debug-mode"
"$BT/aapt2" link $DBG -o build/unsigned.apk -I "$ANDROID_JAR" --manifest AndroidManifest.xml \
  --java build/gen -A assets build/res.zip

find build/gen src -name '*.java' > build/sources.txt
javac -source 8 -target 8 -bootclasspath "$ANDROID_JAR" -classpath "$ANDROID_JAR" \
  -d build/classes @build/sources.txt 2>build/javac.log || { grep -v 'bootstrap class path' build/javac.log; exit 1; }
find build/classes -name '*.class' > build/classes.txt
"$BT/d8" --release --min-api 24 --lib "$ANDROID_JAR" --output build/dex $(cat build/classes.txt)
cp build/unsigned.apk build/withdex.apk
python3 -c 'import zipfile,sys; z=zipfile.ZipFile(sys.argv[1],"a",zipfile.ZIP_DEFLATED); z.write("build/dex/classes.dex","classes.dex"); z.close()' build/withdex.apk

"$BT/zipalign" -f -p 4 build/withdex.apk build/aligned.apk

VERSION=$(sed -n 's/.*android:versionName="\([^"]*\)".*/\1/p' AndroidManifest.xml | head -1)
if [ -n "${KEYSTORE:-}" ]; then
  APK="$OUT/radio-tv-$VERSION.apk"
  "$BT/apksigner" sign --ks "$KEYSTORE" --ks-pass "pass:${KS_PASS}" --ks-key-alias "${KEY_ALIAS}" \
    --key-pass "pass:${KEY_PASS:-${KS_PASS}}" --out "$APK" build/aligned.apk
else
  APK="$OUT/radio-tv-$VERSION-debugsigned.apk"
  DBG="${DEBUG_KEYSTORE:-$HOME/.android/radio-tv-debug.keystore}"
  if [ ! -f "$DBG" ]; then
    mkdir -p "$(dirname "$DBG")"
    keytool -genkeypair -keystore "$DBG" -storepass android -keypass android -alias debug \
      -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Radio TV debug" >/dev/null 2>&1
  fi
  "$BT/apksigner" sign --ks "$DBG" --ks-pass pass:android --out "$APK" build/aligned.apk
fi
"$BT/apksigner" verify --print-certs "$APK" | head -3
echo "$APK"
