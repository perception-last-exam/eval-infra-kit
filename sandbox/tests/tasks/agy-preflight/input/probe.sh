echo "== id"; id | cut -c1-80
echo "== pypi page"; curl -sS -m 30 -o /dev/null -w "%{http_code}\n" https://pypi.org/simple/pip/ 2>&1 | tail -1
echo "== pip install (system python, user site)"; pip install --quiet tinycss2 2>&1 | tail -2 | cut -c1-200; python3 -c "import tinycss2; print('tinycss2', tinycss2.__version__)" 2>&1 | tail -1
echo "== venv + pip"; python3 -m venv --system-site-packages /work/venv >/dev/null 2>&1 && /work/venv/bin/pip install --quiet --no-cache-dir trimesh 2>&1 | tail -2 | cut -c1-200; /work/venv/bin/python -c "import trimesh; print('trimesh', trimesh.__version__)" 2>&1 | tail -1
echo "== hugging face file"; curl -sS -m 60 -L -o /tmp/hf.json -w "%{http_code} %{size_download} bytes\n" https://huggingface.co/bert-base-uncased/resolve/main/config.json 2>&1 | tail -1
echo "== github raw file"; curl -sS -m 60 -L -o /tmp/gh.txt -w "%{http_code} %{size_download} bytes\n" https://raw.githubusercontent.com/PixarAnimationStudios/OpenUSD/v24.11/README.md 2>&1 | tail -1
echo "== git clone"; rm -rf /tmp/clone && timeout 90 git clone --quiet --depth 1 https://github.com/pypa/sampleproject /tmp/clone 2>&1 | tail -1 | cut -c1-200; ls /tmp/clone 2>/dev/null | head -3 | tr '\n' ' '; echo
echo "== torch wheel index"; curl -sS -m 30 -o /dev/null -w "%{http_code}\n" https://download.pytorch.org/whl/cu124/ 2>&1 | tail -1
echo "== host not on the list"; curl -sS -m 20 -o /dev/null -w "%{http_code}\n" https://example.com/ 2>&1 | tail -1
echo "== plain http"; curl -sS -m 20 -o /dev/null -w "%{http_code}\n" http://pypi.org/ 2>&1 | tail -1
echo "== gpus listed by nvidia-smi"; nvidia-smi --query-gpu=index,name --format=csv,noheader 2>&1 | head -9; echo "CUDA_VISIBLE_DEVICES=$CUDA_VISIBLE_DEVICES R2S_GPU=${R2S_GPU:-unset}"; type -p nvidia-smi
echo "== gpu render"; blender -b --python /task/render.py 2>&1 | grep -E "RENDER_DONE|TOTAL|rror" | head -6
echo "== login file readable by commands?"; test -r ~/.gemini/antigravity-cli/antigravity-oauth-token && echo readable || echo not-readable
echo "== done"
