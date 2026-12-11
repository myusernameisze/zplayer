#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
BUILD_DIR="${PROJECT_DIR}/.appimage-build"
APPDIR="${BUILD_DIR}/AppDir"
RUNTIME_URL="https://github.com/AppImage/type2-runtime/releases/latest/download/runtime-x86_64"
RUNTIME_BIN="${BUILD_DIR}/runtime-x86_64"
PAYLOAD_SQFS="${BUILD_DIR}/payload.sqfs"
OUT_APPIMAGE="${PROJECT_DIR}/zPlayer-x86_64.AppImage"

cleanup() {
    python3 -B -c "import shutil, sys; shutil.rmtree(sys.argv[1], ignore_errors=True)" "${BUILD_DIR}"
}
trap cleanup EXIT

cleanup
mkdir -p "${APPDIR}/usr/bin" \
         "${APPDIR}/usr/libexec" \
         "${APPDIR}/usr/lib" \
         "${APPDIR}/usr/share/zplayer/zplayer_app" \
         "${APPDIR}/usr/share/zplayer/zplayer_app/shaders"

echo "[1/5] Downloading AppImage type2-runtime..."
wget -q --show-progress -O "${RUNTIME_BIN}" "${RUNTIME_URL}"
chmod +x "${RUNTIME_BIN}"

echo "[2/5] Populating AppDir metadata and zPlayer sources..."
cat > "${APPDIR}/AppRun" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
APPDIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
export PATH="${PATH}:${APPDIR}/usr/bin"
export ZPLAYER_BUNDLED_LIB_DIR="${APPDIR}/usr/lib"
exec /usr/bin/python3 -B "${APPDIR}/usr/share/zplayer/zplayer" "$@"
EOF
chmod +x "${APPDIR}/AppRun"

cp "${SCRIPT_DIR}/zplayer.desktop" "${APPDIR}/zplayer.desktop"
cp "${SCRIPT_DIR}/zplayer.svg" "${APPDIR}/zplayer.svg"
ln -s "zplayer.svg" "${APPDIR}/.DirIcon"

cp "${PROJECT_DIR}/zplayer" "${APPDIR}/usr/share/zplayer/zplayer"
chmod +x "${APPDIR}/usr/share/zplayer/zplayer"
cp "${PROJECT_DIR}/zplayer_app/"*.py "${APPDIR}/usr/share/zplayer/zplayer_app/"
cp "${PROJECT_DIR}/zplayer_app/style.css" "${APPDIR}/usr/share/zplayer/zplayer_app/style.css"
cp "${PROJECT_DIR}/zplayer_app/shaders/"*.glsl "${APPDIR}/usr/share/zplayer/zplayer_app/shaders/"

echo "[3/5] Bundling ffmpeg, ffprobe, libmpv.so.2, and shared library dependencies..."
cp -L /usr/bin/ffmpeg "${APPDIR}/usr/libexec/ffmpeg"
cp -L /usr/bin/ffprobe "${APPDIR}/usr/libexec/ffprobe"
chmod +x "${APPDIR}/usr/libexec/ffmpeg" "${APPDIR}/usr/libexec/ffprobe"

for tool in ffmpeg ffprobe; do
    cat > "${APPDIR}/usr/bin/${tool}" <<EOF
#!/usr/bin/env bash
set -euo pipefail
BIN_DIR="\$(cd -- "\$(dirname -- "\${BASH_SOURCE[0]}")" && pwd)"
APPDIR="\$(cd -- "\${BIN_DIR}/../.." && pwd)"
export LD_LIBRARY_PATH="\${APPDIR}/usr/lib\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
exec "\${APPDIR}/usr/libexec/${tool}" "\$@"
EOF
    chmod +x "${APPDIR}/usr/bin/${tool}"
done

LIBMPV_REAL="$(readlink -f /usr/lib/x86_64-linux-gnu/libmpv.so.2)"
cp -L "${LIBMPV_REAL}" "${APPDIR}/usr/lib/libmpv.so.2"

should_exclude() {
    local base="$1"
    case "${base}" in
        libc.so*|libm.so*|libdl.so*|librt.so*|libpthread.so*|libresolv.so*|ld-linux*)
            return 0 ;;
        libgcc_s*|libstdc++*)
            return 0 ;;
        libGL*|libEGL*|libgbm*|libdrm*|libvulkan*|libwayland*|libX11*|libxcb*|libxkb*)
            return 0 ;;
        libglib*|libgobject*|libgio*|libgmodule*|libgtk*|libgdk*|libadwaita*)
            return 0 ;;
        libpango*|libcairo*|libharfbuzz*|libfontconfig*|libfreetype*|libfribidi*|libepoxy*|libpixman*)
            return 0 ;;
        libpipewire*|libpulse*|libasound*|libdbus*|libsystemd*|libudev*)
            return 0 ;;
        libz.so*|libexpat*|libmount*|libblkid*|libselinux*|libpcre2*|libffi.so*)
            return 0 ;;
        libmpv.so*)
            return 0 ;;
    esac
    return 1
}

declare -A COPIED_LIBS=()
for target in "${LIBMPV_REAL}" /usr/bin/ffmpeg /usr/bin/ffprobe; do
    while IFS= read -r line; do
        # Parse lines like: "	libfoo.so.1 => /usr/lib/x86_64-linux-gnu/libfoo.so.1 (0x...)"
        if [[ "${line}" =~ ^[[:space:]]*([^[:space:]]+)[[:space:]]+=\>[[:space:]]+(/[^[:space:]]+) ]]; then
            soname="${BASH_REMATCH[1]}"
            libpath="${BASH_REMATCH[2]}"
            if should_exclude "${soname}"; then
                continue
            fi
            if [[ -n "${COPIED_LIBS[${soname}]:-}" ]]; then
                continue
            fi
            if [[ -f "${libpath}" ]]; then
                cp -L "${libpath}" "${APPDIR}/usr/lib/${soname}"
                COPIED_LIBS["${soname}"]=1
            fi
        fi
    done < <(ldd "${target}")
done

echo "[4/5] Creating SquashFS payload..."
COMP_ALGO="${ZPLAYER_APPIMAGE_COMP:-zstd}"
mksquashfs "${APPDIR}" "${PAYLOAD_SQFS}" -root-owned -noappend -comp "${COMP_ALGO}" >/dev/null

echo "[5/5] Assembling ${OUT_APPIMAGE}..."
cat "${RUNTIME_BIN}" "${PAYLOAD_SQFS}" > "${OUT_APPIMAGE}"
chmod +x "${OUT_APPIMAGE}"

echo "Built ${OUT_APPIMAGE} ($(du -h "${OUT_APPIMAGE}" | cut -f1))"
