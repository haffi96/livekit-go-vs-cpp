#!/bin/sh
# Builds the LiveKit Rust SDK's local_video subscriber used by `run.py --view`.
#
# Pinned rust-sdks commit, plus one patch (viewer.patch) adding three options:
#   --track-name       show only this camera; every other track is unsubscribed, so the viewer
#                      decodes one stream only
#   --window-title     title the window, so you can tell the Go and C++ viewers apart
#   --stats-in-window  draw the stats in a panel above the video instead of a second window
# Nothing else in the viewer changes.
#
#   viewer/build.sh                 clone from GitHub
#   RUST_SDKS_SRC=<path> viewer/build.sh   clone from a local checkout instead (faster)
set -e
COMMIT=e354280b0ee38defda765bbdc513cb174644476d
here=$(cd "$(dirname "$0")" && pwd)
src=${RUST_SDKS_SRC:-https://github.com/livekit/rust-sdks}
dir="$here/rust-sdks"
if [ ! -d "$dir" ]; then
  git clone --quiet --no-checkout "$src" "$dir"
fi
cd "$dir"
git fetch --quiet origin "$COMMIT" 2>/dev/null || true
git checkout --quiet --force "$COMMIT"
git submodule --quiet update --init --recursive
git apply "$here/viewer.patch"
cargo build --release -p local_video -F desktop --bin subscriber
echo "$dir/target/release/subscriber"
