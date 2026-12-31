# r2s-base for Docker: same content as r2s-base.def (Apptainer).
# Built and tested on Docker 25.0.3 (RTX A6000). Differences from Apptainer: ../ALIGNMENT.md.
#   docker build -t r2s-base:0.3.4 -f image/Dockerfile image/
# Base pinned by digest (the one the tested image was built from); a moving tag would change the image silently.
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
ARG LOCK_PY312=b4fd928e6781934156b008f2ba9c1c66ad2ebfe7e1be06db1f683737c646a47e
ARG LOCK_BLENDER_PY311=2c0f87c1634fd7bea74b3fe573386d3b244c98fd9ce856616e15a211f7758aac
COPY requirements/py312.lock requirements/blender-py311.lock requirements/py312.in requirements/blender-py311.in /opt/r2s-pkgs/requirements/
RUN printf '%s  %s\n' "${LOCK_PY312}" /opt/r2s-pkgs/requirements/py312.lock "${LOCK_BLENDER_PY311}" /opt/r2s-pkgs/requirements/blender-py311.lock \
      | sha256sum -c - \
 && python3 -m pip install --quiet --no-cache-dir --break-system-packages --require-hashes --no-deps \
      -r /opt/r2s-pkgs/requirements/py312.lock \
 && /opt/blender/4.5/python/bin/python3.11 -m pip install --quiet --no-cache-dir --require-hashes --no-deps \
      --target /opt/r2s-pkgs/blender-py311 -r /opt/r2s-pkgs/requirements/blender-py311.lock \
 && echo /opt/r2s-pkgs/blender-py311 > /opt/blender/4.5/python/lib/python3.11/site-packages/r2s-pkgs.pth

# Agents install with plain "pip install"; send that to the user's own site (the image is read-only at run time).
# "user = true" goes to /usr/pip.conf, which only the system Python's pip reads: in /etc/pip.conf it also applied inside virtual
# environments, where pip then refused every install or put it outside the environment.
# Written after the installs above, so those go to the system site.
RUN printf '[global]\nbreak-system-packages = true\ndisable-pip-version-check = true\n' > /etc/pip.conf \
 && printf '[global]\nuser = true\n' > /usr/pip.conf

LABEL org.real2sim.version=0.3.4 \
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

# OptiX needs the "graphics" driver capability as well as "compute" (to verify on the Docker machine).
ENV PATH=/home/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/home/agent NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics
WORKDIR /work
