# r2s-base for Docker: same content as r2s-base.def (Apptainer).
# Built and tested on Docker 25.0.3 (RTX A6000). Differences from Apptainer: ../ALIGNMENT.md.
#   docker build -t r2s-base:0.3.3 -f image/Dockerfile image/
# Base pinned by digest (the one the tested image was built from); a moving tag would change the image silently.
# Stage 1: Cycles CUDA kernels for GPUs that Blender's official build leaves out. Blender 4.5.3 ships ready-made
# kernels for sm_50..sm_89 and sm_120, but none for sm_80 (A100) or sm_90 (H100). On those cards the driver compiles
# Blender's generic PTX on the first Cycles render of every fresh container: about 5 min on an H100, 474 s measured on
# an A6000 with its own kernel removed. This stage builds the missing kernels the way Blender's CMake does
# (intern/cycles/kernel/CMakeLists.txt, CYCLES_CUDA_KERNEL_ADD), with the same CUDA (12.8, which Blender used for
# its shipped kernels) from checksum-pinned sources. Check: the same recipe for sm_86 reproduced Blender's own
# kernel_sm_86 within 128 bytes, and an A6000 render with it matched the shipped kernel (7 of 230,400 pixels off by 1/255).
FROM ubuntu:24.04@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b AS cycles-kernels
ARG APT_SNAPSHOT=20261201T000000Z
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends ca-certificates \
 && apt-get update -qq --snapshot "${APT_SNAPSHOT}" && apt-get install -y -qq --no-install-recommends --snapshot "${APT_SNAPSHOT}" \
      g++ curl ca-certificates xz-utils zstd \
 && rm -rf /var/lib/apt/lists/*
# Blender source (sha256 of https://download.blender.org/source/blender-4.5.3.tar.xz; its published md5 also matches,
# and its intern/cycles equals git tag v4.5.3) and NVIDIA's CUDA 12.8.1 redist archives (sha256 from redistrib_12.8.1.json).
ARG BLENDER_SRC_SHA256=f92af47f3761eb68bc70b74d7dddcb72fcb3038b76d847c6441e5b90b6f19275
ARG CUDA_REDIST=https://developer.download.nvidia.com/compute/cuda/redist
ARG CYCLES_EXTRA_CUDA_ARCHS="sm_80 sm_90"
RUN set -e; mkdir -p /build/cuda /build/out; cd /build \
 && curl -fsSL "https://download.blender.org/source/blender-4.5.3.tar.xz" -o blender-src.tar.xz \
 && echo "${BLENDER_SRC_SHA256}  blender-src.tar.xz" | sha256sum -c - \
 && tar -xJf blender-src.tar.xz blender-4.5.3/intern/cycles && rm blender-src.tar.xz \
 && for p in cuda_nvcc/linux-x86_64/cuda_nvcc-linux-x86_64-12.8.93-archive.tar.xz:9961b3484b6b71314063709a4f9529654f96782ad39e72bf1e00f070db8210d3 \
             cuda_cudart/linux-x86_64/cuda_cudart-linux-x86_64-12.8.90-archive.tar.xz:8d566b5fe745c46842dc16945cf36686227536decd2302c372be86da37faca68 \
             cuda_cccl/linux-x86_64/cuda_cccl-linux-x86_64-12.8.90-archive.tar.xz:0740e9e01e4f15e17c5ab8d68bba4f8ec0eb6b84edccba4ac45112d2d2174e4b; do \
      curl -fsSL "${CUDA_REDIST}/${p%%:*}" -o a.tar.xz && echo "${p##*:}  a.tar.xz" | sha256sum -c - \
      && tar -xJf a.tar.xz -C cuda --strip-components=1 && rm a.tar.xz; done \
 && K=/build/blender-4.5.3/intern/cycles/kernel \
 && for arch in ${CYCLES_EXTRA_CUDA_ARCHS}; do \
      cuda/bin/nvcc -arch=${arch} --cubin $K/device/cuda/kernel.cu -D CCL_NAMESPACE_BEGIN= -D CCL_NAMESPACE_END= -D NVCC \
        -m 64 -I $K/.. -I $K/device/cuda --use_fast_math -o out/kernel_${arch}.cubin -Wno-deprecated-gpu-targets \
        -D WITH_NANOVDB -std=c++17 & done; wait \
 && for arch in ${CYCLES_EXTRA_CUDA_ARCHS}; do test -s out/kernel_${arch}.cubin; zstd -q -19 --rm out/kernel_${arch}.cubin; done \
 && ls -l out

# Stage 2: the image.
FROM ubuntu:24.04@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b
ARG BLENDER_VERSION=4.5.3
# From https://download.blender.org/release/Blender4.5/blender-4.5.3.sha256 (change together with BLENDER_VERSION).
ARG BLENDER_SHA256=975c58fcb244273838534bba771e64ad87739216b0f9b39a888531a49a72d845
ENV DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8

# apt from a dated Ubuntu snapshot, so a rebuild installs the same package versions. The snapshot server is
# HTTPS-only and the base image has no CA certificates, so ca-certificates comes from the normal archive first.
ARG APT_SNAPSHOT=20261201T000000Z
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends ca-certificates \
 && apt-get update -qq --snapshot "${APT_SNAPSHOT}" && apt-get install -y -qq --no-install-recommends --snapshot "${APT_SNAPSHOT}" \
      python3 python3-venv python3-pip python3-dev build-essential git curl ca-certificates \
      ffmpeg jq unzip xz-utils procps iproute2 less file ripgrep util-linux \
      libx11-6 libxi6 libxxf86vm1 libxfixes3 libxrender1 libxkbcommon0 libsm6 libice6 \
      libgl1 libegl1 libglib2.0-0 libgomp1 \
 && rm -rf /var/lib/apt/lists/*

# The tarball is checked against its published sha256; the build fails on a mismatch. (The Apptainer image
# copies an unpacked Blender 4.5.3 from the build host instead of downloading it.)
RUN curl -fsSL "https://download.blender.org/release/Blender4.5/blender-${BLENDER_VERSION}-linux-x64.tar.xz" -o /tmp/blender.tar.xz \
 && echo "${BLENDER_SHA256}  /tmp/blender.tar.xz" | sha256sum -c - \
 && mkdir -p /opt/blender && tar -xJf /tmp/blender.tar.xz -C /opt/blender --strip-components=1 \
 && rm /tmp/blender.tar.xz && ln -sf /opt/blender/blender /usr/local/bin/blender

# Python packages from the shared lock files (same as r2s-base.def; ALIGNMENT.md item 18). Exact versions with hashes,
# nothing resolved at build time. The labels name the lock digests; a stale copy fails the build here.
ARG LOCK_PY312=e83831d85870f597b55e7293b5ac3d52d1af7b28054a99c266793856a0e73943
ARG LOCK_BLENDER_PY311=ef1ec6924eab307f2f3f5bd986a35594bd7d36e71f3c4131612bae30632a461d
COPY requirements/py312.lock requirements/blender-py311.lock requirements/py312.in requirements/blender-py311.in /opt/r2s-pkgs/requirements/
RUN printf '%s  %s\n' "${LOCK_PY312}" /opt/r2s-pkgs/requirements/py312.lock "${LOCK_BLENDER_PY311}" /opt/r2s-pkgs/requirements/blender-py311.lock \
      | sha256sum -c - \
 && python3 -m pip install --quiet --no-cache-dir --break-system-packages --require-hashes --no-deps \
      -r /opt/r2s-pkgs/requirements/py312.lock \
 && /opt/blender/4.5/python/bin/python3.11 -m pip install --quiet --no-cache-dir --require-hashes --no-deps \
      --target /opt/r2s-pkgs/blender-py311 -r /opt/r2s-pkgs/requirements/blender-py311.lock \
 && echo /opt/r2s-pkgs/blender-py311 > /opt/blender/4.5/python/lib/python3.11/site-packages/r2s-pkgs.pth

# Agents install with plain "pip install"; send that to the user's own site (the image is read-only at run time).
# Written after the installs above, so those go to the system site.
RUN printf '[global]\nbreak-system-packages = true\nuser = true\ndisable-pip-version-check = true\n' > /etc/pip.conf

LABEL org.real2sim.version=0.3.3 \
      org.real2sim.blender_sha256=975c58fcb244273838534bba771e64ad87739216b0f9b39a888531a49a72d845 \
      org.real2sim.lock.py312=${LOCK_PY312} \
      org.real2sim.lock.blender_py311=${LOCK_BLENDER_PY311}

# EGL on the GPU: the NVIDIA container toolkit (1.14.5 here) mounts libEGL_nvidia but not its glvnd vendor file,
# so EGL fell back to Mesa's software renderer (llvmpipe). With this file glvnd tries NVIDIA first; in a container
# without a GPU that library is absent and glvnd falls back to Mesa as before.
RUN mkdir -p /usr/share/glvnd/egl_vendor.d \
 && printf '{\n    "file_format_version" : "1.0.0",\n    "ICD" : {\n        "library_path" : "libEGL_nvidia.so.0"\n    }\n}\n' \
      > /usr/share/glvnd/egl_vendor.d/10_nvidia.json

# Mount points used by the runner (agent and verifier containers).
RUN mkdir -p /work /task /opt/state /opt/agents /opt/r2s /opt/probes /run/r2s /home/agent /gt /submission /verifier /out

# Extra Cycles kernels from stage 1 (A100, H100). Added last; everything above has the same content as 0.3.2.
COPY --from=cycles-kernels /build/out/ /opt/blender/4.5/scripts/addons_core/cycles/lib/

# OptiX needs the "graphics" driver capability as well as "compute" (to verify on the Docker machine).
ENV PATH=/home/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/home/agent NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics
WORKDIR /work
