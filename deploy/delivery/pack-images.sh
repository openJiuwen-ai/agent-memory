#!/usr/bin/env bash
# 交付物打包（F14 §5 / C1b）：产出版本化离线包。
#
# 用法：
#   ./pack-images.sh --profile online --output /tmp/agent-memory-bundle
#
# 产出（<output>/）：
#   images/<service>.tar     docker save 的镜像 tar（按 compose 服务逐个导出）
#   SHA256SUMS               全部镜像 tar 的 sha256 清单（校验依据）
#   bundle-manifest.txt      镜像名:tag → 摘要 + 打包时间与配置模板说明
#   config/                  该 profile 的 config.yml 与 .env.example 模板
#
# 不推 registry、不含密钥：AgentMemoryRootApiKey 等凭据由部署方在目标环境注入
# （.env 由部署方填写；config 模板中的 ${VAR} 引用保持不变）。
set -euo pipefail

PROFILE="online"
OUTPUT=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) PROFILE="$2"; shift 2 ;;
    --output) OUTPUT="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/../docker/$PROFILE" && pwd)"
[[ -d "$COMPOSE_DIR" ]] || { echo "unknown profile: $PROFILE" >&2; exit 2; }
OUTPUT="${OUTPUT:-$PWD/agent-memory-bundle-$PROFILE}"
mkdir -p "$OUTPUT/images" "$OUTPUT/config"

# 必需 env 仅用于 docker compose config 解析（镜像名不含 ${VAR} 时可全空）。
export AGENT_MEMORY_ROOT_API_KEY="${AGENT_MEMORY_ROOT_API_KEY:-pack-placeholder}"
export LLM_API_KEY="${LLM_API_KEY:-pack-placeholder}"
export POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-pack-placeholder}"
export POSTGRES_DB="${POSTGRES_DB:-agent_memory}"
export POSTGRES_USER="${POSTGRES_USER:-agent_memory}"
export EMBEDDER_BASE_URL="${EMBEDDER_BASE_URL:-https://embed.invalid/v1}"
export RERANKER_BASE_URL="${RERANKER_BASE_URL:-https://rerank.invalid}"

SERVICES=($(docker compose -f "$COMPOSE_DIR/docker-compose.yml" config --services | sort))
echo "profile=$PROFILE services: ${SERVICES[*]}"

STAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
{
  echo "agent-memory offline bundle"
  echo "profile:   $PROFILE"
  echo "packed at: $STAMP"
  echo "images (name:tag = image digest):"
} > "$OUTPUT/bundle-manifest.txt"

for svc in "${SERVICES[@]}"; do
  image="$(docker compose -f "$COMPOSE_DIR/docker-compose.yml" config "$svc" \
    | awk '/^[[:space:]]+image:/ {print $2}' | head -1)"
  if [[ -z "$image" ]]; then
    echo "skip $svc (build from source; app image built on target via compose --build)" \
      >> "$OUTPUT/bundle-manifest.txt"
    continue
  fi
  digest="$(docker inspect --format '{{index .RepoDigests 0}}' "$image" 2>/dev/null || echo "$image (no digest — pulled without manifest?)")"
  echo "$image = $digest" >> "$OUTPUT/bundle-manifest.txt"
  tar_path="$OUTPUT/images/${svc}.tar"
  echo "saving $image -> $tar_path"
  docker save "$image" -o "$tar_path"
done

cp "$COMPOSE_DIR/config.yml" "$OUTPUT/config/config.yml"
cp "$COMPOSE_DIR/.env.example" "$OUTPUT/config/env.example"
cp "$COMPOSE_DIR/docker-compose.yml" "$OUTPUT/config/docker-compose.yml"

( cd "$OUTPUT/images" && sha256sum ./*.tar > "$OUTPUT/SHA256SUMS" )
echo
echo "bundle ready: $OUTPUT"
echo "verify with : (cd $OUTPUT && sha256sum -c SHA256SUMS)"
echo "install doc : deploy/docker/README.md（.env 填好后 docker compose up -d --build）"
