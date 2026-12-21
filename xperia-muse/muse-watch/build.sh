#!/usr/bin/env bash
# Gradleなし手動ビルド: aapt2 + javac + d8 + zipalign + apksigner
set -euo pipefail
cd "$(dirname "$0")"

TOOLCHAIN="${ANDROID_TOOLCHAIN:-$HOME/workspace/android-toolchain}"
export JAVA_HOME="$TOOLCHAIN/jdk"
export PATH="$JAVA_HOME/bin:$PATH"
BT="$TOOLCHAIN/sdk/build-tools/34.0.0"
ANDROID_JAR="$TOOLCHAIN/sdk/platforms/android-34/android.jar"
OUT_APK="musewatch.apk"

rm -rf build
mkdir -p build/gen build/classes build/dex

# リソースコンパイル + リンク (R.java生成)
"$BT/aapt2" compile --dir res -o build/res.zip
"$BT/aapt2" link -o build/app-unsigned.apk \
    -I "$ANDROID_JAR" \
    --manifest AndroidManifest.xml \
    --java build/gen \
    build/res.zip

# Javaコンパイル
find src build/gen -name '*.java' > build/sources.txt
"$JAVA_HOME/bin/javac" -encoding UTF-8 -source 8 -target 8 \
    -bootclasspath "$ANDROID_JAR" \
    -d build/classes @build/sources.txt

# dex化
"$BT/d8" --lib "$ANDROID_JAR" --min-api 29 \
    --output build/dex $(find build/classes -name '*.class')

# classes.dexをAPKへ追加
cp build/app-unsigned.apk build/app-with-dex.apk
(cd build/dex && "$JAVA_HOME/bin/jar" uf ../app-with-dex.apk classes.dex)

# zipalign + 署名 (debug keystore)
"$BT/zipalign" -f 4 build/app-with-dex.apk build/app-aligned.apk
if [ ! -f debug.keystore ]; then
    "$JAVA_HOME/bin/keytool" -genkeypair -v \
        -keystore debug.keystore -storepass android -keypass android \
        -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 \
        -dname "CN=Android Debug,O=Android,C=US" >/dev/null
fi
"$BT/apksigner" sign --ks debug.keystore \
    --ks-pass pass:android --key-pass pass:android \
    --out "$OUT_APK" build/app-aligned.apk
"$BT/apksigner" verify "$OUT_APK"
echo "built: $OUT_APK"
