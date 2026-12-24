#!/usr/bin/env bash
# Builds the search plugin against the DLLs of the Jellyfin you run, installs it and restarts
# Jellyfin. No .NET needed on the host.
#   plugin/build.sh <jellyfin container> <jellyfin plugins folder>
set -euo pipefail
container="${1:?name the Jellyfin container}"
plugins="${2:?name the Jellyfin plugins folder}"
here="$(cd "$(dirname "$0")" && pwd)"
dest="$plugins/HouseSearch_1.0.0.0"
about="$(docker exec "$container" /jellyfin/jellyfin --version 2>&1 || true)"   # it exits 1 even when it answers
version="$(grep -oE '[0-9]+\.[0-9]+\.[0-9]+' <<<"$about" | head -1)"
from="$(cat "$here"/*.cs "$here"/*.csproj "$here/meta.json" | sha256sum | cut -c1-16) $version"
if [[ "$(cat "$dest/built-from" 2>/dev/null)" == "$from" ]]; then
  echo "search plugin: already installed for Jellyfin $version"
  exit 0
fi
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cp "$here"/*.cs "$here"/*.csproj "$work/"
docker cp -q "$container:/jellyfin" "$work/server"
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e DOTNET_CLI_TELEMETRY_OPTOUT=1 -v "$work:/src" -w /src \
  mcr.microsoft.com/dotnet/sdk:10.0 dotnet build -c Release -v quiet -nologo -p:JellyfinDir=/src/server -o /src/out
mkdir -p "$dest"
install -m 644 "$work/out/Jellyfin.Plugin.HouseSearch.dll" "$dest/"
sed "s/\"targetAbi\": \"[^\"]*\"/\"targetAbi\": \"$version.0\"/" "$here/meta.json" > "$dest/meta.json"
echo "$from" > "$dest/built-from"
docker restart "$container" >/dev/null
echo "search plugin: installed for Jellyfin $version"
