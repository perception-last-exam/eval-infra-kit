# The solver's sandbox: agent CLIs, MuJoCo, OpenUSD and the usual Python packages, plus the video. No ground truth.
FROM node:22-bookworm-slim AS cli
ARG CODEX=0.173.0
ARG CLAUDE=2.1.351
WORKDIR /cli
RUN npm pack --silent @anthropic-ai/claude-code-linux-x64@${CLAUDE} && tar xzf *.tgz && mv package claude && rm *.tgz \
 && npm pack --silent @openai/codex@${CODEX}-linux-x64 && tar xzf *.tgz && mv package codex && rm *.tgz

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates ripgrep jq git procps ffmpeg libosmesa6 libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir mujoco==3.12.0 usd-core numpy scipy pillow opencv-python-headless trimesh matplotlib
COPY --from=cli /cli /opt/cli
RUN ln -s /opt/cli/claude/claude /opt/cli/codex/vendor/*/bin/codex /usr/local/bin/ && claude --version && codex --version
COPY check_scene.py /opt/check_scene.py
COPY input.mp4 /work/input.mp4
RUN useradd -m -u 1001 agent && mkdir -p /work/output && chown -R agent /work
ENV MUJOCO_GL=osmesa
WORKDIR /work
