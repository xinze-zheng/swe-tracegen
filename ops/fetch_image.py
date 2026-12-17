"""Fetch a public Docker Hub image without docker and unpack it as a plain directory tree (no chroot needed later).

Used for vllm/vllm-openai-rocm:qwen4 (the recipe's MI355X day-0 build: vLLM from Inferact/nur + amd-kernels), whose
python packages run on the pod's own Ubuntu 22.04 with our Python 3.14. Layers are applied in order with OCI whiteouts.
  python3 fetch_image.py vllm/vllm-openai-rocm qwen4 /root/tracegen/qwen4-image
SAVED=1 uses OUT/manifest.json and OUT/config.json instead of the tag (the tag is mutable): setup_pod.sh copies them
from vllm-image/ and any cached layers from $TRACEGEN_ROOT/cache/qwen4-image/blobs; missing layers are fetched by digest.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request

repo, tag, out = sys.argv[1], sys.argv[2], sys.argv[3]
blobs, root = os.path.join(out, "blobs"), os.path.join(out, "rootfs")
os.makedirs(blobs, exist_ok=True)


def token():
    u = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
    return json.load(urllib.request.urlopen(u, timeout=60))["token"]


def get(path, accept=None):
    req = urllib.request.Request(f"https://registry-1.docker.io/v2/{repo}/{path}",
                                 headers={"Authorization": f"Bearer {token()}", **({"Accept": accept} if accept else {})})
    return urllib.request.urlopen(req, timeout=600)


if os.environ.get("SAVED") == "1":
    man = json.load(open(os.path.join(out, "manifest.json")))
else:
    man = json.load(get(f"manifests/{tag}", "application/vnd.docker.distribution.manifest.v2+json"))
    json.dump(man, open(os.path.join(out, "manifest.json"), "w"), indent=1)
    cfg = get(f"blobs/{man['config']['digest']}").read()
    open(os.path.join(out, "config.json"), "wb").write(cfg)
layers = man["layers"]
print(f"{len(layers)} layers, {sum(l['size'] for l in layers) / 1e9:.1f} GB compressed", flush=True)

for i, l in enumerate(layers):
    d = l["digest"]
    f = os.path.join(blobs, d.replace("sha256:", ""))
    if os.path.exists(f) and os.path.getsize(f) == l["size"]:
        continue
    for attempt in range(5):
        try:
            h, t0 = hashlib.sha256(), time.time()
            with get(f"blobs/{d}") as r, open(f + ".part", "wb") as w:
                while chunk := r.read(1 << 22):
                    h.update(chunk)
                    w.write(chunk)
            assert "sha256:" + h.hexdigest() == d, "digest mismatch"
            os.replace(f + ".part", f)
            print(f"layer {i} {l['size'] / 1e9:.2f} GB in {time.time() - t0:.0f} s", flush=True)
            break
        except Exception as e:
            print(f"layer {i} attempt {attempt}: {e}", flush=True)
            time.sleep(10)
    else:
        sys.exit(f"layer {i} failed")

if os.path.exists(root):
    sys.exit(f"{root} exists; move it aside before unpacking again")
if os.path.exists(root + ".partial"):  # leftover of an interrupted unpack
    shutil.rmtree(root + ".partial")
os.makedirs(root + ".partial")
tmp_tar = os.path.join(out, "layer.tar")
for i, l in enumerate(layers):
    blob = os.path.join(blobs, l["digest"].replace("sha256:", ""))
    if open(blob, "rb").read(4) == b"\x28\xb5\x2f\xfd":  # zstd, although the manifest says tar.gzip
        subprocess.run(["zstd", "-d", "-q", "-f", "-T0", blob, "-o", tmp_tar], check=True)
        blob = tmp_tar
    with tarfile.open(blob) as tf:
        members = []
        for m in tf.getmembers():
            name = m.name.lstrip("./")
            base, dirn = os.path.basename(name), os.path.dirname(name)
            if base == ".wh..wh..opq":  # opaque dir: drop lower-layer contents
                p = os.path.join(root + ".partial", dirn)
                if os.path.isdir(p) and not os.path.islink(p):
                    for c in os.listdir(p):
                        cp = os.path.join(p, c)
                        shutil.rmtree(cp) if os.path.isdir(cp) and not os.path.islink(cp) else os.unlink(cp)
                continue
            if base.startswith(".wh."):
                p = os.path.join(root + ".partial", dirn, base[4:])
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                elif os.path.lexists(p):
                    os.unlink(p)
                continue
            if m.isdev():  # device nodes are not needed
                continue
            p = os.path.join(root + ".partial", name)
            if os.path.lexists(p) and not (os.path.isdir(p) and m.isdir()):
                shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.unlink(p)
            members.append(m)
        tf.extractall(root + ".partial", members=members, filter="tar" if hasattr(tarfile, "data_filter") else None)
    print(f"unpacked layer {i}", flush=True)
# absolute symlinks (e.g. _rocm_sdk_core/lib/libamdhip64.so.7 -> /usr/local/...) would point at the pod's own /usr:
# make them relative inside the tree
for d, dirs, files in os.walk(root + ".partial"):
    for n in dirs + files:
        p = os.path.join(d, n)
        if os.path.islink(p) and os.readlink(p).startswith("/"):
            t = os.path.join(root + ".partial", os.readlink(p).lstrip("/"))
            os.unlink(p)
            os.symlink(os.path.relpath(t, d), p)
os.replace(root + ".partial", root)
if os.path.exists(tmp_tar):
    os.unlink(tmp_tar)
print("done", root, flush=True)
