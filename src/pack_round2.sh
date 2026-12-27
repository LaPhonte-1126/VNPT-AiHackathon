#!/usr/bin/env bash
# Đóng gói và tự kiểm Round 2 (chạy trong WSL Ubuntu, KHÔNG chạy trong PowerShell/CMD).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STAGE="${1:-/tmp/vnpt_round2_stage}"
OUT_DIR="${2:-$REPO_ROOT/dist_round2}"
IMAGE="${IMAGE:-vnpt-builder-harness:v1}"
AGENT_PATH="vnpt_agent.agent:VNPTBuilderAgent"

rm -rf "$STAGE"
mkdir -p "$STAGE/wheels" "$OUT_DIR"

cp "$REPO_ROOT/submission.json" "$REPO_ROOT/Dockerfile" "$REPO_ROOT/requirements.txt" "$REPO_ROOT/README.md" "$STAGE/"
cp -r "$REPO_ROOT/kit/vnpt_agent" "$STAGE/vnpt_agent"
find "$STAGE/vnpt_agent" -name "__pycache__" -type d -exec rm -rf {} +
find "$STAGE/vnpt_agent" -name "*.py[cod]" -delete
cp "$REPO_ROOT/kit/.wheelcache/py312-linux.tar" "$STAGE/wheels/py312-linux.tar"

if [ -f "$REPO_ROOT/bao_cao_ky_thuat.pdf" ]; then
  cp "$REPO_ROOT/bao_cao_ky_thuat.pdf" "$STAGE/bao_cao_ky_thuat.pdf"
else
  echo "[CẢNH BÁO] Chưa có bao_cao_ky_thuat.pdf (bắt buộc <= 5 trang ở gốc code.zip khi nộp 31/12/2026)."
fi

echo "==> Build image $IMAGE (linux/amd64)"
docker build --platform linux/amd64 -t "$IMAGE" "$STAGE"

echo "==> Self-test read-only, no-network, uid 65534, 2 vCPU, 4 GB RAM"
docker run --rm --network none --read-only --user 65534:65534 \
  --tmpfs /tmp:size=1g --tmpfs /work:size=1g -e HOME=/work \
  --cap-drop ALL --security-opt no-new-privileges --memory 4g --cpus 2 \
  -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" -c "
import importlib, importlib.metadata, platform
from harbor.agents.base import BaseAgent
m, c = '$AGENT_PATH'.split(':')
cls = getattr(importlib.import_module(m), c)
assert issubclass(cls, BaseAgent), 'lớp agent phải là lớp con BaseAgent'
print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor'))
"
docker image inspect -f '{{.Architecture}} {{.Config.WorkingDir}}' "$IMAGE"

echo "==> Pack code.zip & image.tar.gz"
rm -f "$OUT_DIR/code.zip" "$OUT_DIR/image.tar.gz"
(cd "$STAGE" && zip -qr "$OUT_DIR/code.zip" .)
docker save "$IMAGE" | gzip > "$OUT_DIR/image.tar.gz"
(cd "$OUT_DIR" && sha256sum image.tar.gz code.zip > SHA256SUMS.txt && cat SHA256SUMS.txt)
ls -lh "$OUT_DIR/code.zip" "$OUT_DIR/image.tar.gz"
