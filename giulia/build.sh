#!/bin/bash
# Compila giulia.c (ARM a 32 bit, per la libc di Android) con clang e lld:  bash build.sh <file in uscita>
set -euo pipefail
OUT=$(realpath -m "$1"); cd "$(dirname "$0")"; T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
CC="clang --target=armv7a-linux-androideabi -nostdlib -fuse-ld=lld"
for l in c dl; do $CC -shared -Wl,-soname,lib$l.so -x c /dev/null -o "$T/lib$l.so"; done          # solo i nomi: le librerie vere sono nel firmware
$CC -marm -mfloat-abi=softfp -Os -fPIE -pie -fno-builtin -fno-stack-protector -fno-ident -Wall -Wno-unused-parameter -Wno-deprecated-non-prototype \
  -Wl,--hash-style=both,--no-as-needed,--unresolved-symbols=ignore-all,--build-id=none,-s -Wl,-dynamic-linker,/system/bin/linker \
  giulia.c "$T/libc.so" "$T/libdl.so" -o "$OUT"
