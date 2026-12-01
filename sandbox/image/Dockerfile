# r2s-base for Docker: same content as r2s-base.def (Apptainer).
# NOT built or run by the author: the machine it was written on has no Docker. See ../DOCKER_HANDOFF.md.
#   docker build -t r2s-base:0.1 -f image/Dockerfile image/
FROM ubuntu:24.04
ARG BLENDER_VERSION=4.5.3
ENV DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8

RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
      python3 python3-venv python3-pip python3-dev build-essential git curl ca-certificates \
      ffmpeg jq unzip xz-utils procps iproute2 less file ripgrep util-linux \
      libx11-6 libxi6 libxxf86vm1 libxfixes3 libxrender1 libxkbcommon0 libsm6 libice6 \
      libgl1 libegl1 libglib2.0-0 libgomp1 \
 && rm -rf /var/lib/apt/lists/*

# TODO(hand-off): pin the tarball with a sha256 check. The Apptainer image copies an unpacked Blender
# 4.5.3 from the build host instead of downloading it.
RUN curl -fsSL "https://download.blender.org/release/Blender4.5/blender-${BLENDER_VERSION}-linux-x64.tar.xz" -o /tmp/blender.tar.xz \
 && mkdir -p /opt/blender && tar -xJf /tmp/blender.tar.xz -C /opt/blender --strip-components=1 \
 && rm /tmp/blender.tar.xz && ln -sf /opt/blender/blender /usr/local/bin/blender

# Agents install with plain "pip install"; send that to the user's own site (the image is read-only at run time).
RUN printf '[global]\nbreak-system-packages = true\nuser = true\ndisable-pip-version-check = true\n' > /etc/pip.conf \
 && PIP_USER=0 python3 -m pip install --no-cache-dir --break-system-packages \
      numpy==2.1.3 pillow==11.0.0 scipy==1.14.1 opencv-python-headless==4.10.0.84 usd-core==25.2

# Mount points used by the runner (agent and verifier containers).
RUN mkdir -p /work /task /opt/state /opt/agents /opt/r2s /opt/probes /run/r2s /home/agent /gt /submission /verifier /out

# OptiX needs the "graphics" driver capability as well as "compute" (to verify on the Docker machine).
ENV PATH=/home/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/home/agent NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics
WORKDIR /work
