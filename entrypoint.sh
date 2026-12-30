#!/bin/sh
set -eu

DATA_DIR="${DATA_DIR:-/data}"
mkdir -p "$DATA_DIR/llbot" "$DATA_DIR/bridge"

# LLBot data (login state, auth/webui tokens) lives in the persistent data folder.
if [ ! -L /app/llbot/data ]; then
  rm -rf /app/llbot/data
  ln -s "$DATA_DIR/llbot" /app/llbot/data
fi

# Tokens come from environment variables, never from the image.
if [ -n "${LLBOT_AUTH_TOKEN:-}" ]; then
  printf '%s' "$LLBOT_AUTH_TOKEN" > "$DATA_DIR/llbot/auth_token.txt"
fi
if [ -n "${WEBUI_TOKEN:-}" ]; then
  printf '%s' "$WEBUI_TOKEN" > "$DATA_DIR/llbot/webui_token.txt"
fi

# Bridge files: refresh code/persona each start, keep history/state/config data.
cp /opt/lili-bridge/bridge.py /opt/lili-bridge/persona.txt "$DATA_DIR/bridge/"

python3 - <<'PY'
import json, os
cfg = {
    "owner_qq": int(os.environ["OWNER_QQ"]),
    "onebot_token": os.environ["ONEBOT_WS_TOKEN"],
    "ws_url": "ws://127.0.0.1:3001",
    "llm_base_url": os.environ.get("LLM_BASE_URL", "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1"),
    "llm_model": os.environ.get("LLM_MODEL", "deepseek-v4.1-flash"),
    "llm_vision_model": os.environ.get("LLM_VISION_MODEL", "qwen3-vl-flash"),
    "llm_api_key": os.environ.get("LLM_API_KEY", ""),
    "llm_timeout": 60,
    "daily_limit": 500,
}
path = os.path.join(os.environ.get("DATA_DIR", "/data"), "bridge", "config.json")
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
PY

# Start LLBot (original entrypoint) with OneBot11 + NT protocol plugins.
export ONEBOT_WS_HOST=127.0.0.1
export ONEBOT_WS_PORT=3001
/startup.sh --plugin @luckylillia-dev/plugin-nt-protocol --plugin @luckylillia-dev/plugin-onebot11 &
LLBOT_PID=$!

# Start bridge; it retries the WebSocket until LLBot is up.
python3 "$DATA_DIR/bridge/bridge.py" &
BRIDGE_PID=$!

trap 'kill $LLBOT_PID $BRIDGE_PID 2>/dev/null || true' TERM INT
wait $LLBOT_PID
