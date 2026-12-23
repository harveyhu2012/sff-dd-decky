#!/usr/bin/env bash
# Build cloud_redirect.so for DroidDeck (Android arm64 Linux guest).
#
# Usage inside the DroidDeck Linux guest:
#   ./build-android-arm64.sh
#
# Optional environment overrides:
#   CC / CXX                 compiler binaries (default: gcc-15 / g++-15)
#   CR_BUILD_DIR             CMake build dir (default: <repo>/build)
#   CR_PROTOBUF_SRC          protobuf 3.15.3 source root (default: <repo>/third_party/protobuf-3.15.3)
#   CR_PROTOBUF_BUILD_DIR    protobuf CMake build dir (default: <repo>/build-protobuf)
#   CR_PB_INCLUDE_DIR        prebuilt protobuf source headers (contains google/protobuf)
#   CR_PB_LITE_LIB           prebuilt libprotobuf-lite.a for aarch64 (skips building protobuf)
#   CR_CMAKE_TOOLCHAIN_FILE  optional CMake toolchain file for cross builds
#   CR_CMAKE_EXTRA_ARGS      extra arguments passed to the CloudRedirect CMake configure
#   JOBS                     parallel compile jobs (default: nproc)
#
# Steam's arm64 steamclient statically links protobuf 3.15.3 without exported
# serialization symbols. This module links libprotobuf-lite.a (PIC) of the same
# version and bridges messages through MessageLite::SerializeToArray /
# ParseFromArray (see src/platform/linux/pb_bridge.*).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CC="${CC:-gcc-15}"
CXX="${CXX:-g++-15}"
JOBS="${JOBS:-$(nproc 2>/dev/null || echo 4)}"
CR_BUILD_DIR="${CR_BUILD_DIR:-$ROOT/build}"
PB_SRC="${CR_PROTOBUF_SRC:-$ROOT/third_party/protobuf-3.15.3}"
PB_BUILD="${CR_PROTOBUF_BUILD_DIR:-$ROOT/build-protobuf}"
PB_LITE_LIB="${CR_PB_LITE_LIB:-}"
PB_INCLUDE_DIR="${CR_PB_INCLUDE_DIR:-}"

if [[ -z "$PB_LITE_LIB" || -z "$PB_INCLUDE_DIR" ]]; then
    if [[ ! -d "$PB_SRC/src/google/protobuf" || ! -d "$PB_SRC/cmake" ]]; then
        echo "ERROR: protobuf 3.15.3 source not found at: $PB_SRC" >&2
        echo "       Extract protobuf-3.15.3 there, or set CR_PROTOBUF_SRC," >&2
        echo "       or point CR_PB_LITE_LIB + CR_PB_INCLUDE_DIR at an existing build." >&2
        exit 1
    fi
fi

if [[ -z "$PB_LITE_LIB" ]]; then
    echo "=== building protobuf-lite 3.15.3 (aarch64 static, PIC) ==="
    cmake -S "$PB_SRC/cmake" -B "$PB_BUILD" \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_C_COMPILER="$CC" -DCMAKE_CXX_COMPILER="$CXX" \
        -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
        -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
        -Dprotobuf_BUILD_TESTS=OFF \
        -Dprotobuf_BUILD_PROTOC_BINARIES=OFF \
        -Dprotobuf_BUILD_SHARED_LIBS=OFF \
        -Dprotobuf_BUILD_LIBPROTOC=OFF \
        -Dprotobuf_INSTALL=OFF
    cmake --build "$PB_BUILD" --target libprotobuf-lite -j "$JOBS"
    PB_LITE_LIB="$PB_BUILD/libprotobuf-lite.a"
fi
if [[ -z "$PB_INCLUDE_DIR" ]]; then
    PB_INCLUDE_DIR="$PB_SRC/src"
fi

echo "=== building cloud_redirect.so (Release) ==="
CMAKE_ARGS=(
    -S "$ROOT" -B "$CR_BUILD_DIR"
    -DCMAKE_BUILD_TYPE=Release
    -DCMAKE_C_COMPILER="$CC" -DCMAKE_CXX_COMPILER="$CXX"
    -DCR_PB_INCLUDE_DIR="$PB_INCLUDE_DIR"
    -DCR_PB_LITE_LIB="$PB_LITE_LIB"
)
if [[ -n "${CR_CMAKE_TOOLCHAIN_FILE:-}" ]]; then
    CMAKE_ARGS+=("-DCMAKE_TOOLCHAIN_FILE=$CR_CMAKE_TOOLCHAIN_FILE")
fi
if [[ -n "${CR_CMAKE_EXTRA_ARGS:-}" ]]; then
    # shellcheck disable=SC2206
    EXTRA=( $CR_CMAKE_EXTRA_ARGS )
    CMAKE_ARGS+=("${EXTRA[@]}")
fi
cmake "${CMAKE_ARGS[@]}"
cmake --build "$CR_BUILD_DIR" --target cloud_redirect -j "$JOBS"

OUT="$CR_BUILD_DIR/cloud_redirect.so"
if [[ ! -f "$OUT" ]]; then
    echo "ERROR: build finished but $OUT is missing" >&2
    exit 1
fi
ls -l "$OUT"
file "$OUT" || true
echo "OK: $OUT"
