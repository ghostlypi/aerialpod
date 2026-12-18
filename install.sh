#!/usr/bin/env bash
# AerialPod user install: app into an isolated venv (or pipx), plus GNOME
# integration (.desktop + icon) under ~/.local. No root needed.
#
#   ./install.sh            install or update
#   ./install.sh uninstall  remove everything it installed
#   ./install.sh ai         add the local AI ad detector (GPU recommended)
#   ./install.sh freetoken  (re)install just its FreeToken engine
#
# Works on any Fedora/GNOME machine with python3 >= 3.11. On macOS it
# installs the venv + launcher only (no .desktop/icon; MPRIS is Linux-only).
set -euo pipefail
cd "$(dirname "$0")"

APP=aerialpod
DAEMON="$APP-daemon"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
VENV_DIR="$HOME/.local/opt/$APP"
UNIT_DIR="$HOME/.config/systemd/user"
DBUS_DIR="$HOME/.local/share/dbus-1/services"

uninstall() {
    echo "Removing AerialPod…"
    if [[ "$(uname)" == "Linux" ]] && command -v systemctl >/dev/null; then
        systemctl --user disable --now "$DAEMON.service" 2>/dev/null || true
    fi
    rm -f "$UNIT_DIR/$DAEMON.service" "$DBUS_DIR/org.aerialpod.Daemon.service"
    command -v systemctl >/dev/null && systemctl --user daemon-reload 2>/dev/null || true
    pipx uninstall "$APP" 2>/dev/null || true
    rm -rf "$VENV_DIR" "$HOME/.local/opt/$APP-ai" "$HOME/.local/opt/$APP-freetoken"
    rm -f "$BIN_DIR/$APP" "$BIN_DIR/$DAEMON" "$APPS_DIR/$APP.desktop" \
          "$ICON_DIR/$APP.svg" \
          "$HOME/.local/share/icons/hicolor/256x256/apps/$APP.png"
    command -v update-desktop-database >/dev/null && update-desktop-database "$APPS_DIR" || true
    echo "Done. (Data in ~/.local/share/$APP and the keyring entry were kept;"
    echo " remove them manually if you want a clean slate.)"
    exit 0
}
[[ "${1:-}" == "uninstall" ]] && uninstall

# --- optional: the ad detector's toolchain --------------------------------
# torch, faster-whisper and SemIf are gigabytes, GPU-specific, and SemIf is
# not on PyPI, so they live in their own venv rather than the app's. The
# daemon only ever runs ads/pipeline.py under this venv's python; an install
# without it simply receives ad timestamps from a peer that has one.
# AERIALPOD_AI_VENV moves it, as it does for the daemon (ads/detector.py).
AI_VENV_DIR="${AERIALPOD_AI_VENV:-$HOME/.local/opt/$APP-ai}"
SEMIF_REF=23cf1f39fc9534fe81437200959b6dfc7106e45a   # TheoLeeCJ/SemIf, pinned

install_ai() {
    echo "Installing the ad-detection toolchain into $AI_VENV_DIR…"
    # 3.12: the newest Python that torch 2.10 and llama-cpp-python both ship
    # for without surprises. uv can fetch it; otherwise use what is here.
    if command -v uv >/dev/null 2>&1; then
        uv venv --clear --python 3.12 "$AI_VENV_DIR"
        PIP=(uv pip install --python "$AI_VENV_DIR/bin/python")
        REBUILD=(--reinstall --no-cache)
    else
        # No uv: find a 3.12 to build the venv from. The system python3 is
        # usually newer, and torch, PyAV and friends ship no wheels for it —
        # pip then tries to compile them and dies on missing headers.
        AI_PY=${AERIALPOD_AI_PYTHON:-}
        if [[ -z $AI_PY ]]; then
            for candidate in "$(command -v python3.12 || true)" \
                             "$HOME/miniforge3/envs/$APP-ai-py/bin/python3.12"; do
                [[ -n $candidate && -x $candidate ]] && { AI_PY=$candidate; break; }
            done
        fi
        if [[ -z $AI_PY ]]; then
            AI_PY=python3
            echo "warning: no Python 3.12 found (install uv, or set AERIALPOD_AI_PYTHON);" >&2
            echo "         trying $("$AI_PY" --version 2>&1), which may lack wheels." >&2
        fi
        echo "Using $AI_PY ($("$AI_PY" --version 2>&1))"
        "$AI_PY" -m venv --clear "$AI_VENV_DIR"
        "$AI_VENV_DIR/bin/pip" install --quiet --upgrade pip
        PIP=("$AI_VENV_DIR/bin/pip" install)
        REBUILD=(--force-reinstall --no-cache-dir --no-deps)
    fi
    # The llamacpp extra runs the GGUF model when FreeToken can't (below).
    "${PIP[@]}" \
        "semif-phase1[llamacpp] @ git+https://github.com/TheoLeeCJ/SemIf@$SEMIF_REF" \
        "faster-whisper>=1.1" \
        "av<17"   # faster-whisper 1.2 passes metadata_errors=; PyAV 19 rejects it, 16 works

    # llama-cpp-python, rebuilt from a pinned commit: no release yet reads
    # Qwen4's GGUF (architecture qwen4exp), and the PyPI one is CPU-only
    # besides. It is the fallback when FreeToken can't run. Built with CUDA it
    # runs SemIf's batches on the GPU even for the weights left in RAM:
    # ~1.2 s a line. That needs a CUDA toolkit matching
    # torch's (12.8): nvcc on PATH, /usr/local/cuda, or a conda env made with
    #   conda create -n aerialpod-cuda -c conda-forge cuda-version=12.8 cuda-nvcc \
    #       cuda-cudart-dev libcublas-dev cuda-nvrtc-dev cuda-nvml-dev "gxx_linux-64=14"
    # (its GCC 14, because nvcc refuses newer host compilers). Without one the
    # build is CPU-only, and still works, slowly.
    LLAMA_REF=c4efd1b38fdf97a6c6c132ae5fa8c80f6bfbd400   # abetlen/llama-cpp-python; vendors llama.cpp 56354d96
    CUDA_ENV=${AERIALPOD_CUDA_HOME:-$HOME/miniforge3/envs/$APP-cuda}
    NVCC=$(command -v nvcc || true)
    [[ -z $NVCC && -x /usr/local/cuda/bin/nvcc ]] && NVCC=/usr/local/cuda/bin/nvcc
    [[ -z $NVCC && -x $CUDA_ENV/bin/nvcc ]] && NVCC=$CUDA_ENV/bin/nvcc
    BUILD_ENV=()
    if [[ -n $NVCC ]]; then
        TOOLKIT=$(dirname "$(dirname "$NVCC")")
        BUILD_ENV=(CUDACXX="$NVCC" PATH="$TOOLKIT/bin:$PATH"
                   CMAKE_ARGS="-DGGML_CUDA=on -DCMAKE_CUDA_ARCHITECTURES=native -DCUDAToolkit_ROOT=$TOOLKIT")
        HOST_CXX=$TOOLKIT/bin/x86_64-conda-linux-gnu-g++
        [[ -x $HOST_CXX ]] && BUILD_ENV+=(CC="${HOST_CXX%++}cc" CXX="$HOST_CXX" CUDAHOSTCXX="$HOST_CXX")
        echo "Building llama-cpp-python with CUDA from $TOOLKIT (several minutes)…"
    else
        echo "No CUDA toolkit found; building llama-cpp-python for the CPU only (several minutes)…"
    fi
    env "${BUILD_ENV[@]}" CMAKE_BUILD_PARALLEL_LEVEL="$(nproc)" \
        "${PIP[@]}" "${REBUILD[@]}" \
        "llama-cpp-python @ git+https://github.com/abetlen/llama-cpp-python@$LLAMA_REF" \
        || echo "note: llama-cpp-python build failed; no fallback when FreeToken can't run" >&2
    # The rebuild re-resolves numpy, and SemIf pins it.
    "${PIP[@]}" "numpy==2.2.6"
    install_freetoken
}

# --- the default detector's engine: FreeToken -------------------------------
# Qwen4 35B-A3B runs through FreeToken (ads/ft_scorer.py), which needs a newer
# torch (CUDA 13) than the venv above, so it gets a venv of its own. Without it
# the pipeline runs the same model on llama.cpp, about five times slower.
# freetoken-scoring, which reads the answer logits FreeToken otherwise throws
# away, comes from our fork of it; AERIALPOD_FREETOKEN_SCORING points pip
# elsewhere (a local checkout's contrib/scoring, say).
FT_VENV_DIR="${AERIALPOD_FREETOKEN_VENV:-$HOME/.local/opt/$APP-freetoken}"
FREETOKEN_VERSION=0.2.5
FLASHINFER_VERSION=0.6.18.post1   # the version freetoken 0.2.5 pins
FREETOKEN_FORK=ssh://git@reliable-rocky.pi:2222/ghostlypi/FreeToken.git   # jithub
FREETOKEN_FORK_REF=1a25b147347e65d92f712041aaf1b475ff9a0279   # branch aerialpod
FREETOKEN_SCORING="${AERIALPOD_FREETOKEN_SCORING:-freetoken-scoring @ git+$FREETOKEN_FORK@$FREETOKEN_FORK_REF#subdirectory=contrib/scoring}"

install_freetoken() {
    echo "Installing FreeToken into $FT_VENV_DIR…"
    local release=https://github.com/FlashML-org/FreeToken/releases/download/v$FREETOKEN_VERSION
    # torch comes from PyPI (its 2.14 wheel is the CUDA 13 build); flashinfer's
    # prebuilt kernels from its own index; the ggml kernels for GGUF models
    # from the release's kernel-cache wheel, so nothing needs nvcc.
    local packages=(
        "freetoken[accel]==$FREETOKEN_VERSION"
        "$release/freetoken_kernel_cache-$FREETOKEN_VERSION%2Bcu130-py3-none-linux_x86_64.whl"
        "flashinfer-python==$FLASHINFER_VERSION"
        "flashinfer-cubin==$FLASHINFER_VERSION"
        "flashinfer-jit-cache==$FLASHINFER_VERSION"
    )
    local index=(--extra-index-url https://flashinfer.ai/whl
                 --extra-index-url https://flashinfer.ai/whl/cu130)
    if command -v uv >/dev/null 2>&1; then
        uv venv --clear --python 3.12 "$FT_VENV_DIR"
        uv pip install --python "$FT_VENV_DIR/bin/python" --index-strategy unsafe-best-match \
            "${index[@]}" "${packages[@]}"
    else
        local py=${AERIALPOD_AI_PYTHON:-$(command -v python3.12 || echo python3)}
        "$py" -m venv --clear "$FT_VENV_DIR"
        "$FT_VENV_DIR/bin/pip" install --quiet --upgrade pip
        "$FT_VENV_DIR/bin/pip" install "${index[@]}" "${packages[@]}"
    fi
    # --no-deps: it needs only freetoken, and must not re-resolve torch.
    "$FT_VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1 \
        && "$FT_VENV_DIR/bin/python" -m pip install --no-deps "$FREETOKEN_SCORING" \
        || uv pip install --python "$FT_VENV_DIR/bin/python" --no-deps "$FREETOKEN_SCORING"
    echo "Done. Restart the daemon to pick it up:"
    echo "  systemctl --user restart $DAEMON"
    exit 0
}
[[ "${1:-}" == "ai" ]] && install_ai
[[ "${1:-}" == "freetoken" ]] && install_freetoken

# --- app install: pipx if available, else a dedicated venv ---------------
# Stop the daemon first: rebuilding the venv under a running one pulls its own
# files out from under it — ads/pipeline.py vanishing mid-detection, say.
# It is restarted below.
if [[ "$(uname)" == "Linux" ]] && command -v systemctl >/dev/null; then
    systemctl --user stop "$DAEMON.service" 2>/dev/null || true
fi
if command -v pipx >/dev/null 2>&1; then
    echo "Installing with pipx…"
    pipx install --force .
else
    echo "pipx not found — installing into $VENV_DIR"
    # Use the system python explicitly: conda/miniforge pythons work too, but
    # the system one is guaranteed present on every Fedora machine.
    PY=/usr/bin/python3
    [[ -x $PY ]] || PY=python3
    "$PY" -m venv --clear "$VENV_DIR"
    "$VENV_DIR/bin/pip" install --quiet --upgrade pip
    "$VENV_DIR/bin/pip" install --quiet .
    mkdir -p "$BIN_DIR"
    ln -sf "$VENV_DIR/bin/$APP" "$BIN_DIR/$APP"
    ln -sf "$VENV_DIR/bin/$DAEMON" "$BIN_DIR/$DAEMON"
fi

# --- GNOME integration (Linux only) ---------------------------------------
if [[ "$(uname)" == "Linux" ]]; then
    PNG_ICON_DIR="$HOME/.local/share/icons/hicolor/256x256/apps"
    mkdir -p "$APPS_DIR" "$ICON_DIR" "$PNG_ICON_DIR"

    # Icon: a PNG at data/icons/aerialpod.png (256×256 or 512×512, square)
    # takes priority over the bundled SVG — drop your own there and re-run.
    # GNOME's icon loader stretches non-square PNGs to fit the square slot
    # (a squished/oval logo shipped this way once — see git history), so
    # verify squareness from the PNG's own IHDR chunk before installing it.
    if [[ -f data/icons/$APP.png ]]; then
        read -r png_w < <(od -An -tu4 --endian=big -j 16 -N 4 "data/icons/$APP.png")
        read -r png_h < <(od -An -tu4 --endian=big -j 20 -N 4 "data/icons/$APP.png")
        if [[ "${png_w// /}" != "${png_h// /}" ]]; then
            echo "error: data/icons/$APP.png is ${png_w// /}x${png_h// /}, not square." >&2
            echo "       A non-square icon gets stretched into a squished oval by GNOME." >&2
            echo "       Crop it to a square (matching its actual artwork bounds) and re-run." >&2
            exit 1
        fi
        cp data/icons/$APP.png "$PNG_ICON_DIR/$APP.png"
        rm -f "$ICON_DIR/$APP.svg"   # PNG wins; don't leave a competing SVG
        echo "Using custom PNG icon."
    else
        cp data/icons/$APP.svg "$ICON_DIR/$APP.svg"
        rm -f "$PNG_ICON_DIR/$APP.png"
    fi

    # Desktop entry — absolute Exec path: GNOME's launcher environment may
    # not have ~/.local/bin on PATH
    sed "s|^Exec=.*|Exec=$BIN_DIR/$APP|" data/$APP.desktop > "$APPS_DIR/$APP.desktop"
    command -v update-desktop-database >/dev/null && update-desktop-database "$APPS_DIR" || true
    command -v gtk-update-icon-cache >/dev/null && \
        gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" || true

    # --- background service --------------------------------------------
    # Sync, the peer mesh and feed refresh live in a daemon so they keep
    # working with the window closed. The D-Bus service file also makes it
    # start on demand, so the window never has to wait for you to start it.
    mkdir -p "$UNIT_DIR" "$DBUS_DIR"
    sed "s|__BIN__|$BIN_DIR|g" data/systemd/$DAEMON.service > "$UNIT_DIR/$DAEMON.service"
    sed "s|__BIN__|$BIN_DIR|g" data/dbus-1/org.aerialpod.Daemon.service \
        > "$DBUS_DIR/org.aerialpod.Daemon.service"

    if command -v systemctl >/dev/null; then
        systemctl --user daemon-reload 2>/dev/null || true
        # Restart rather than start: an update should replace the running one.
        if systemctl --user enable "$DAEMON.service" 2>/dev/null; then
            systemctl --user restart "$DAEMON.service" 2>/dev/null || true
            echo "Background sync service enabled (starts with your session)."
        else
            echo "note: could not enable the user service — AerialPod will run" >&2
            echo "      sync inside the window instead, which still works." >&2
        fi
    fi
fi

echo
echo "Installed. Launch 'AerialPod' from the GNOME overview, or run: $BIN_DIR/$APP"
if [[ "$(uname)" == "Linux" ]]; then
    echo "Background service: systemctl --user status $DAEMON"
fi
