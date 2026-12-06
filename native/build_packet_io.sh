#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
output=$1
compiler=${2:-gcc}
(cd vendor/sqlite && sha256sum --status -c SHA256SUMS)
"$compiler" -std=c99 -O3 -fPIC -shared -fvisibility=hidden -Wall -Wextra -Werror -pedantic \
  -I vendor/sqlite packet_io.c -o "$output"
