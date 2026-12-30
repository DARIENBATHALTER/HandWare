#!/usr/bin/env bash
# build.sh -- makes the PlayStation helper: gsplay (out of gsplay.c and chiaki-ng's library) and gspad (a controller).
# Everything stays in ~/.handware/playstation. ./install runs this for you; it is safe to run again.
#   needs: Xcode's command line tools, and  brew install cmake pkgconf ffmpeg openssl@3 json-c opus libevent
set -e
HERE=$(cd "$(dirname "$0")" && pwd); W=$HOME/.handware/playstation; PIN=def191b43e20712294dea77eab97b6696a145924
BREW=$(brew --prefix)
for n in cmake pkg-config; do command -v $n >/dev/null || { echo "Missing: $n. Run ./install --playstation, or the brew line at the top of this file."; exit 1; }; done
mkdir -p "$W"; cd "$W"
SSL=$BREW/opt/openssl@3; export CC="cc -I$SSL/include" CXX="c++ -I$SSL/include"      # Homebrew may have a newer OpenSSL in the common folder
export PATH=$W/venv/bin:$PATH PKG_CONFIG_PATH=$BREW/opt/ffmpeg/lib/pkgconfig:$BREW/opt/openssl@3/lib/pkgconfig:$BREW/lib/pkgconfig
if [ ! -f src/CMakeLists.txt ]; then
  rm -rf src.new; git init -q src.new
  git -C src.new fetch -q --depth 1 https://github.com/chiaki-ng/chiaki-ng.git $PIN
  git -C src.new checkout -q FETCH_HEAD
  git -C src.new submodule update -q --init --recursive --depth 1 third-party/nanopb third-party/jerasure third-party/gf-complete third-party/curl
  mv src.new src
fi
if [ ! -f build/lib/libchiaki.a ]; then
  [ -d venv ] || python3 -m venv venv
  venv/bin/pip -q install protobuf setuptools
  mkdir -p build; (cd build
  cmake ../src -DCMAKE_BUILD_TYPE=Release -DCMAKE_POLICY_VERSION_MINIMUM=3.5 -DCHIAKI_ENABLE_GUI=OFF -DCHIAKI_ENABLE_CLI=OFF -DCHIAKI_ENABLE_TESTS=OFF \
    -DCHIAKI_ENABLE_STEAMDECK_NATIVE=OFF -DCHIAKI_ENABLE_SETSU=OFF -DCHIAKI_ENABLE_SPEEX=OFF -DCHIAKI_ENABLE_STEAM_SHORTCUT=OFF -DCHIAKI_ENABLE_FFMPEG_DECODER=ON \
    -DUSE_NGHTTP2=OFF -DUSE_LIBIDN2=OFF -DCURL_USE_LIBPSL=OFF -DCURL_USE_LIBSSH2=OFF -DCURL_BROTLI=OFF -DCURL_ZSTD=OFF -DCURL_DISABLE_LDAP=ON -DCHIAKI_LIB_MINIUPNPC_EXTERNAL_PROJECT=ON -DOPENSSL_ROOT_DIR="$BREW/opt/openssl@3" -DPYTHON_EXECUTABLE="$W/venv/bin/python3"
  make -j4 chiaki-lib)
fi
P="libavcodec libavutil libswscale libswresample json-c opus openssl libevent_core"
cc -O2 -Wall -Wno-deprecated-declarations -o gsplay.new "$HERE/gsplay.c" -I$SSL/include -Ibuild/lib/include -Isrc/lib/include -Ibuild/lib/protobuf -Isrc/third-party/nanopb \
  -Isrc/third-party/curl/include $(pkg-config --cflags $P) \
  build/lib/libchiaki.a build/third-party/curl/lib/libcurl.a build/_deps/miniupnpc-build/libminiupnpc.a build/third-party/libjerasure.a build/third-party/libgf_complete.a \
  build/third-party/nanopb/libprotobuf-nanopb.a $(pkg-config --libs $P) -lz -framework CoreFoundation -framework SystemConfiguration -framework Security \
  -framework CoreServices -Wl,-sectcreate,__TEXT,__info_plist,"$HERE/Info.plist"
# macOS keeps background programs off the local network until you allow it, and it can only ask you about an app: so it is one
A="HandWare PlayStation.app"; mkdir -p "$A/Contents/MacOS"; cp "$HERE/Info.plist" "$A/Contents/"; mv gsplay.new "$A/Contents/MacOS/gsplay"
codesign -f -s - "$A"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$W/$A"
ln -sf "$A/Contents/MacOS/gsplay" gsplay
clang -O2 -Wall -fobjc-arc -o gspad.new "$HERE/gspad.m" -framework AppKit -framework GameController && mv gspad.new gspad
echo "The PlayStation helper is ready."
