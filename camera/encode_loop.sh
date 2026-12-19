#!/bin/sh
# Encodes the plain camera source: one 60 s loop per camera resolution, straight out of x265 at
# 300 kbit/s, 10 fps, a keyframe every 30 frames, one slice, no B-frames. Nothing is padded or
# resized afterwards. The picture is a moving ball with the loop time drawn on it, so a frozen
# viewer is easy to spot. Run by the Dockerfile; needs gst-launch-1.0 with x265enc and pango.
set -e
out=${1:-.}
for size in 1920x1080 1920x1536; do
  gst-launch-1.0 -q videotestsrc num-buffers=600 pattern=ball background-color=0xff303840 \
    ! "video/x-raw,format=I420,width=${size%x*},height=${size#*x},framerate=10/1" \
    ! timeoverlay font-desc="Sans 72" halignment=center valignment=center \
    ! x265enc bitrate=300 key-int-max=30 tune=zerolatency speed-preset=ultrafast \
      option-string="bframes=0:scenecut=0:open-gop=0:slices=1:vbv-maxrate=300:vbv-bufsize=300" \
    ! h265parse config-interval=-1 ! "video/x-h265,stream-format=hev1,alignment=au" \
    ! filesink location="$out/loop_$size.hev1"
done
