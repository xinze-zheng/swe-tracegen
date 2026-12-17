#!/usr/bin/env bash
# Small venv that runs the unpacked recipe image's python packages with our uv Python 3.14 (same ABI, same
# Ubuntu 22.04 glibc as the image): a .pth adds the image's dist-packages with site.addsitedir, so its own .pth files run.
set -euo pipefail
R="${IMAGE_ROOT:-/root/tracegen/qwen4-image/rootfs}" V=/root/tracegen/venv-qwen4-image
export PATH="/root/.local/bin:$PATH" UV_CACHE_DIR=/root/tracegen/uv-cache UV_PYTHON_INSTALL_DIR=/root/.local/share/uv/python
[ -x "$V/bin/python" ] || uv venv --python 3.14 "$V"
SPV="$("$V/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
echo "import site; site.addsitedir('$R/usr/local/lib/python3.14/dist-packages')" > "$SPV/qwen4_image.pth"
"$V/bin/python" -c 'import sys, vllm, torch; print(sys.version.split()[0], "vllm", vllm.__version__, vllm.__file__, "torch", torch.__version__)'
