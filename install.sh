#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_NAME="jianying-auto"
PROFILE_CHOICE="auto"

for arg in "$@"; do
  case "$arg" in
    --lite) PROFILE_CHOICE="lite" ;;
    --standard) PROFILE_CHOICE="standard" ;;
    --performance) PROFILE_CHOICE="performance" ;;
    --auto) PROFILE_CHOICE="auto" ;;
  esac
done

PYJD_PIN="git+https://github.com/GuanYixuan/pyJianYingDraft.git@1e228479dda361e312e85f6037002346cf6dca9a"
LOCK_FILE="$REPO_DIR/requirements.lock.txt"

echo "==> [1/4] Checking Python & uv..."
if command -v uv >/dev/null 2>&1; then
  if [ ! -d "$REPO_DIR/.venv" ]; then
    uv venv --python 3.12 "$REPO_DIR/.venv"
  fi
  if [ -f "$LOCK_FILE" ]; then
    uv pip install --python "$REPO_DIR/.venv/bin/python" -r "$LOCK_FILE"
  else
    uv pip install --python "$REPO_DIR/.venv/bin/python" "$PYJD_PIN"
  fi
else
  if [ ! -d "$REPO_DIR/.venv" ]; then
    python3 -m venv "$REPO_DIR/.venv"
  fi
  "$REPO_DIR/.venv/bin/pip" install --upgrade pip
  if [ -f "$LOCK_FILE" ]; then
    "$REPO_DIR/.venv/bin/pip" install -r "$LOCK_FILE"
  else
    "$REPO_DIR/.venv/bin/pip" install "$PYJD_PIN"
  fi
fi

echo "==> [2/4] Checking ffmpeg & cua-driver..."
command -v ffmpeg >/dev/null 2>&1 && echo "  ffmpeg: $(command -v ffmpeg)" || echo "  WARN: ffmpeg not found (install via: brew install ffmpeg)"
if [ "$PROFILE_CHOICE" = "lite" ]; then
  echo "  cua-driver: skipped (--lite offline-only profile)"
else
  command -v cua-driver >/dev/null 2>&1 && echo "  cua-driver: $(command -v cua-driver)" || echo "  WARN: cua-driver not found (install via: curl -fsSL https://cua.ai/driver/install.sh | bash)"
fi

echo "==> [3/4] Running environment verification & hardware profile wizard ($PROFILE_CHOICE)..."
"$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/check_env.py" --init-wizard --set-profile "$PROFILE_CHOICE"
"$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/check_env.py"

echo "==> [4/4] Linking Agent Skill to detected AI clients..."
for target_root in \
  "$HOME/.cc-switch/skills" \
  "$HOME/.gemini/config/skills" \
  "$HOME/.gemini/antigravity-cli/skills" \
  "$HOME/.claude/skills" \
  "$HOME/.codex/skills"; do
  if [ -d "$target_root" ]; then
    if [ -L "$target_root/$SKILL_NAME" ] || [ ! -e "$target_root/$SKILL_NAME" ]; then
      ln -sfn "$REPO_DIR" "$target_root/$SKILL_NAME"
      echo "  Linked -> $target_root/$SKILL_NAME -> $REPO_DIR"
    else
      echo "  WARN: $target_root/$SKILL_NAME is a real directory (not a symlink); run rsync or remove it to avoid script divergence."
    fi
  fi
done

echo "Done."
