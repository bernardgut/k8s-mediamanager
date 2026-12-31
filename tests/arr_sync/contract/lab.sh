#!/usr/bin/env bash
# Throwaway Lidarr, Prowlarr, qBittorrent, Plex and a fake indexer for the contract test, under the chart's restrictions:
# uid 1000, read-only root, no capabilities, one music volume mounted as separate sub-paths. Loopback ports, dummy keys.
# Usage: lab.sh up | down | env
set -euo pipefail

LIDARR_IMAGE=${LIDARR_IMAGE:-ghcr.io/home-operations/lidarr:4.0.0.5292@sha256:84dfd8cd27ea4b0358be81f415893cd9da9728a4f416e08da93721f54240aafb}
PROWLARR_IMAGE=${PROWLARR_IMAGE:-ghcr.io/home-operations/prowlarr:2.7.0.5723@sha256:fcf7498692f97698ea8b8f7078a0f81120a16e7354e4c232b5e3810e3e783dff}
QBITTORRENT_IMAGE=${QBITTORRENT_IMAGE:-ghcr.io/home-operations/qbittorrent:5.3.0@sha256:5a858e61f94cf2712391db32ed03556576c700858f3e62c4c6fcde262443ebd8}
PLEX_IMAGE=${PLEX_IMAGE:-ghcr.io/home-operations/plex:1.43.6.11212@sha256:afd4533e19711e14c95f2f39d2fefe73076e4959a130f8bde8bbb048e2ad2821}
PYTHON_IMAGE=${PYTHON_IMAGE:-docker.io/library/python:3.14-alpine@sha256:fc403c2c50f4565c87acd31ec1c134cd3bbd7819a35f3018307515d7ed1f6c86}
LAB=kmm-music-lab
SUBNET=${LAB_SUBNET:-10.213.77.0/24}
# An unclaimed Plex answers other containers only when they call it by address.
PLEX_IP=${LAB_PLEX_IP:-10.213.77.10}
SECRETS=${LAB_SECRETS:-/tmp/$LAB.secrets}
HARDENED=(--read-only --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,size=256m
  --network "$LAB" --pids-limit 512 --label "$LAB=1")

# nocopy keeps Docker from giving an empty volume the owner of the image's own folder.
sub() { printf 'type=volume,src=%s,dst=%s,volume-subpath=%s,volume-nocopy' "$LAB-music" "$2" "$1"; }

# One dummy secret per file, laid out like the Secrets the chart mounts at /arr-secrets.
secrets() {
  mkdir -p -m 700 "$SECRETS"/{my-lidarr,my-prowlarr,my-qbittorrent,my-plex}
  (
    umask 077
    [[ -s $SECRETS/my-lidarr/api_key ]] || openssl rand -hex 16 | tr -d '\n' >"$SECRETS/my-lidarr/api_key"
    [[ -s $SECRETS/my-lidarr/ui_password ]] || openssl rand -hex 12 | tr -d '\n' >"$SECRETS/my-lidarr/ui_password"
    [[ -s $SECRETS/my-prowlarr/api_key ]] || openssl rand -hex 16 | tr -d '\n' >"$SECRETS/my-prowlarr/api_key"
    [[ -s $SECRETS/my-qbittorrent/api_key ]] || printf 'qbt_%s' "$(openssl rand -hex 14)" >"$SECRETS/my-qbittorrent/api_key"
    [[ -s $SECRETS/my-plex/token ]] || openssl rand -hex 10 | tr -d '\n' >"$SECRETS/my-plex/token"
    { printf 'LIDARR__AUTH__APIKEY=%s\n' "$(<"$SECRETS/my-lidarr/api_key")"
      printf '%s\n' LIDARR__AUTH__METHOD=Forms LIDARR__AUTH__REQUIRED=Enabled LIDARR__SERVER__URLBASE=/lidarr \
        LIDARR__SERVER__PORT=8686 LIDARR__SERVER__TRUSTEDNETWORKS="$SUBNET" LIDARR__APP__INSTANCENAME=Lidarr \
        LIDARR__LOG__LEVEL=info \
        LIDARR__LOG__ANALYTICSENABLED=false DOTNET_gcServer=0 DOTNET_GCConserveMemory=9 \
        DOTNET_GCHeapHardLimit=0x40000000 DOTNET_PROCESSOR_COUNT=1; } >"$SECRETS/lidarr.env"
    { printf 'PROWLARR__AUTH__APIKEY=%s\n' "$(<"$SECRETS/my-prowlarr/api_key")"
      printf '%s\n' PROWLARR__AUTH__METHOD=Forms PROWLARR__AUTH__REQUIRED=Enabled \
        PROWLARR__SERVER__URLBASE=/prowlarr PROWLARR__LOG__ANALYTICSENABLED=false; } >"$SECRETS/prowlarr.env"
  )
}

probe() { curl -s -o /dev/null -w '%{http_code}' "${@:2}" "http://127.0.0.1:$1" || true; }

# qBittorrent refuses a Host header whose port is not its own.
qbittorrent_probe() {
  printf 'Authorization: Bearer %s' "$(<"$SECRETS/my-qbittorrent/api_key")" |
    probe 18080/api/v2/app/version -H @- -H 'Host: qbittorrent:8080'
}

up() {
  secrets
  docker network inspect "$LAB" >/dev/null 2>&1 || docker network create --label "$LAB=1" --subnet "$SUBNET" "$LAB" >/dev/null
  local v
  for v in lidarr prowlarr qbittorrent plex indexer music originals; do
    docker volume create --label "$LAB=1" "$LAB-$v" >/dev/null
  done
  docker run --rm --label "$LAB=1" -v "$LAB-lidarr:/l" -v "$LAB-prowlarr:/p" -v "$LAB-qbittorrent:/q" \
    -v "$LAB-plex:/x" -v "$LAB-indexer:/i" -v "$LAB-music:/m" -v "$LAB-originals:/o" "$PYTHON_IMAGE" sh -c '
      mkdir -p /m/downloads/temp /m/media/music /m/recycle/music /o/local /l/arr-sync /q/qBittorrent /i/albums
      printf "{\"lidarr\": {\"download_path\": \"%s/temp\", \"save_path\": \"%s\"}}" /downloads-music /downloads-music \
        >/q/qBittorrent/categories.json
      chown -R 1000:1000 /l /p /q /x /i /m /o'
  # Folders per category, as the chart sets them.
  docker run --rm -i --user 1000:1000 -v "$LAB-qbittorrent:/q" "$PYTHON_IMAGE" sh -c 'cat >/q/qBittorrent/qBittorrent.conf' <<CONF
[BitTorrent]
Session\DisableAutoTMMByDefault=true
Session\UseCategoryPathsInManualMode=true
Session\TempPathEnabled=true
[LegalNotice]
Accepted=true
[Meta]
MigrationVersion=12
[Preferences]
WebUI\Port=8080
[WebUI]
APIKey=$(<"$SECRETS/my-qbittorrent/api_key")
CONF
  docker run -d --name "$LAB-lidarr" --network-alias lidarr "${HARDENED[@]}" --memory 2g --cpus 1 \
    --env-file "$SECRETS/lidarr.env" -p 127.0.0.1:18686:8686 -v "$LAB-lidarr:/config:nocopy" \
    --mount "$(sub downloads /downloads-music)" --mount "$(sub media/music /music)" \
    --mount "$(sub recycle/music /recycle)" -v "$LAB-originals:/originals:ro" "$LIDARR_IMAGE" >/dev/null
  # As prowlarr.definitions does it in the cluster.
  docker run --rm -i --user 1000:1000 -v "$LAB-prowlarr:/p" "$PYTHON_IMAGE" sh -c '
    mkdir -p /p/Definitions/Custom && cat >/p/Definitions/Custom/lab-site.yml' <"$(dirname "${BASH_SOURCE[0]}")/lab-site.yml"
  docker run -d --name "$LAB-prowlarr" --network-alias prowlarr "${HARDENED[@]}" --memory 768m --cpus 1 \
    --env-file "$SECRETS/prowlarr.env" -p 127.0.0.1:19696:9696 -v "$LAB-prowlarr:/config:nocopy" "$PROWLARR_IMAGE" >/dev/null
  docker run -d --name "$LAB-qbittorrent" --network-alias qbittorrent "${HARDENED[@]}" --memory 512m --cpus 1 \
    -p 127.0.0.1:18080:8080 -v "$LAB-qbittorrent:/config:nocopy" --mount "$(sub downloads /downloads-music)" \
    "$QBITTORRENT_IMAGE" >/dev/null
  docker run --rm -i --user 1000:1000 -v "$LAB-indexer:/data" "$PYTHON_IMAGE" sh -c 'cat >/data/torznab.py' \
    <"$(dirname "${BASH_SOURCE[0]}")/torznab.py"
  docker run -d --name "$LAB-indexer" --network-alias indexer "${HARDENED[@]}" --memory 256m \
    -v "$LAB-indexer:/data:nocopy" "$PYTHON_IMAGE" python3 -u /data/torznab.py >/dev/null
  docker run -d --name "$LAB-plex" --network-alias plex --ip "$PLEX_IP" "${HARDENED[@]}" --tmpfs /run --tmpfs /transcode \
    --memory 1g --cpus 2 -e PLEX_NO_AUTH_NETWORKS="${SUBNET%/*}/255.255.255.0" -p 127.0.0.1:13240:32400 \
    -v "$LAB-plex:/config:nocopy" --mount "$(sub media/music /music),readonly" \
    --mount "type=volume,src=$LAB-originals,dst=/music-local,volume-subpath=local,volume-nocopy,readonly" \
    "$PLEX_IMAGE" >/dev/null
  local i codes
  for ((i = 0; i < 60; i++)); do
    codes="$(probe 18686/lidarr/ping) $(probe 19696/prowlarr/ping) $(qbittorrent_probe) $(probe 13240/library/sections)"
    [[ $codes == "200 200 200 200" ]] && { echo "up after ${i}s; secrets in $SECRETS"; return 0; }
    sleep 1
  done
  echo "not up after 60s (lidarr, prowlarr, qbittorrent, plex): $codes" >&2
  return 1
}

# Removes only what carries the lab's label.
down() {
  docker ps -aq --filter "label=$LAB=1" | xargs -r docker rm -f >/dev/null
  docker volume ls -q --filter "label=$LAB=1" | xargs -r docker volume rm >/dev/null
  docker network ls -q --filter "label=$LAB=1" | xargs -r docker network rm >/dev/null
  [[ $SECRETS == /tmp/$LAB.secrets ]] && rm -rf -- "$SECRETS"
  echo "removed"
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  env) printf 'LIDARR_URL=http://127.0.0.1:18686/lidarr\nPROWLARR_URL=http://127.0.0.1:19696/prowlarr\nQBITTORRENT_URL=http://127.0.0.1:18080\nPLEX_URL=http://127.0.0.1:13240\nSECRETS=%s\n' "$SECRETS" ;;
  *) echo "usage: $0 up | down | env" >&2; exit 2 ;;
esac
