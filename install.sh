#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_NAME="jianying-auto"

echo "==> [1/4] Checking Python & uv..."
if command -v uv >/dev/null 2>&1; then
  if [ ! -d "$REPO_DIR/.venv" ]; then
    uv venv --python 3.12 "$REPO_DIR/.venv"
  fi
  uv pip install --python "$REPO_DIR/.venv/bin/python" \
    "git+https://github.com/GuanYixuan/pyJianYingDraft.git"
else
  if [ ! -d "$REPO_DIR/.venv" ]; then
    python3 -m venv "$REPO_DIR/.venv"
  fi
  "$REPO_DIR/.venv/bin/pip" install --upgrade pip
  "$REPO_DIR/.venv/bin/pip" install "git+https://github.com/GuanYixuan/pyJianYingDraft.git"
fi

echo "==> [2/4] Checking ffmpeg & cua-driver..."
command -v ffmpeg >/dev/null 2>&1 && echo "  ffmpeg: $(command -v ffmpeg)" || echo "  WARN: ffmpeg not found (install via: brew install ffmpeg)"
command -v cua-driver >/dev/null 2>&1 && echo "  cua-driver: $(command -v cua-driver)" || echo "  WARN: cua-driver not found (install via: curl -fsSL https://cua.ai/driver/install.sh | bash)"

echo "==> [3/4] Running environment verification..."
"$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/check_env.py"

echo "==> [4/4] Linking Agent Skill to detected AI clients..."
for target_root in \
  "$HOME/.gemini/config/skills" \
  "$HOME/.gemini/antigravity-cli/skills" \
  "$HOME/.claude/skills" \
  "$HOME/.codex/skills"; do
  if [ -d "$target_root" ]; then
    ln -sfn "$REPO_DIR" "$target_root/$SKILL_NAME"
    echo "  Linked -> $target_root/$SKILL_NAME"
  fi
done

echo "Done."
