#!/bin/sh
# Asserts that a built server image carries at least the fixed versions of the
# Debian packages the Dockerfile's runtime stage upgrades, and prints
# `dpkg-query -W` for them.
#
#   docker/check-image-packages.sh IMAGE [CONTAINER_NAME]
#
# The check runs inside the image as its own unprivileged user, without
# network. Exit status 0 when every package is at or above its fixed version,
# 1 when one is older or missing, 2 on wrong usage.
set -eu

# Keep in step with the runtime stage of the Dockerfile (a unit test compares
# both lists).
PINS="libzstd1=1.5.7+dfsg-1+deb13u1 zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1"

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ] || [ -z "$1" ]; then
    echo "usage: $0 IMAGE [CONTAINER_NAME]" >&2
    exit 2
fi
image=$1
name=${2:-}

set -- run --rm --network none --entrypoint sh
if [ -n "$name" ]; then
    set -- "$@" --name "$name"
fi

# shellcheck disable=SC2016,SC2086
exec docker "$@" "$image" -c '
status=0
packages=
for pin in "$@"; do
    pkg=${pin%%=*}
    want=${pin#*=}
    packages="$packages $pkg"
    if ! have=$(dpkg-query -W -f="\${Version}" "$pkg" 2>/dev/null); then
        echo "FAIL $pkg: not installed" >&2
        status=1
        continue
    fi
    if dpkg --compare-versions "$have" ge "$want"; then
        echo "ok   $pkg $have (fixed in $want)"
    else
        echo "FAIL $pkg $have is older than the fixed $want" >&2
        status=1
    fi
done
dpkg-query -W $packages || true
exit "$status"
' check-image-packages $PINS
