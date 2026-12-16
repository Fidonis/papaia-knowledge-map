#!/bin/sh
# Asserts that a built server image carries at least the fixed versions of the
# Debian packages the Dockerfile's runtime stage upgrades, and prints
# `dpkg-query -W` for them. It also asserts that the image still contains the
# papaia-kit package and that the kit's two token-shaped test vectors, which
# the builder stage removes, are absent.
#
#   docker/check-image-packages.sh IMAGE [CONTAINER_NAME]
#
# The check runs inside the image as its own unprivileged user, without
# network. Exit status 0 when every package is at or above its fixed version
# and the kit check passes, 1 when a package is older or missing, the kit is
# missing or a vector file is still present, 2 on wrong usage.
set -eu

# Keep in step with the runtime stage of the Dockerfile (a unit test compares
# both lists).
PINS="libzstd1=1.5.7+dfsg-1+deb13u1 zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1 libc6=2.41-12+deb13u6 libc-bin=2.41-12+deb13u6 libssl3t64=3.5.10-1~deb13u1 openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 passwd=1:4.17.5-0+deb13u1 login.defs=1:4.17.5-0+deb13u1"

# Keep in step with the builder stage of the Dockerfile (a unit test compares
# both lists). Files under the kit's _data/vectors directory.
KIT_VECTORS="audit.v1.json correlation-id.json"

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

# Arguments of the inner script: the package pins, then "--", then the vector
# file names.
# shellcheck disable=SC2016,SC2086
exec docker "$@" "$image" -c '
status=0
packages=
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
    pin=$1
    shift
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
[ "$#" -gt 0 ] && shift
dpkg-query -W $packages || true

if kit=$(python -c "import importlib.util, sys; s = importlib.util.find_spec(\"papaia_kit\"); sys.exit(1) if s is None else print(s.submodule_search_locations[0])" 2>/dev/null) \
    && [ -f "$kit/__init__.py" ] && [ -d "$kit/_data/vectors" ]; then
    echo "ok   papaia_kit installed at $kit"
    for file in "$@"; do
        if [ -e "$kit/_data/vectors/$file" ]; then
            echo "FAIL papaia_kit/_data/vectors/$file is in the image" >&2
            status=1
        else
            echo "ok   papaia_kit/_data/vectors/$file absent"
        fi
    done
else
    echo "FAIL papaia_kit: package or its vectors directory not in the image" >&2
    status=1
fi
exit "$status"
' check-image-packages $PINS -- $KIT_VECTORS
