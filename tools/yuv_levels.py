"""Decode one frame of a segment and print per-bar luma from the raw Y plane (no range
conversion, unlike -pix_fmt gray which expands limited range), to check the YUV range.

Meant for a segment recorded with the OV5647 colour-bar test pattern on (0x503d=0x80):
limited range gives white ~235 / black ~16, full range ~255 / ~0.
Usage: python tools/yuv_levels.py <segment.mp4> [frame_index]
"""
import subprocess
import sys

import numpy as np

FFMPEG = r"C:\Users\pratz\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.2-full_build\bin\ffmpeg.exe"
W, H = 640, 480


def main():
    frame = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", sys.argv[1], "-vf", f"select=eq(n\\,{frame})",
                          "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"], capture_output=True).stdout
    if len(raw) < W * H:
        print("frame not decoded")
        return
    y = np.frombuffer(raw[: W * H], dtype=np.uint8).reshape(H, W)
    bw = W // 8
    for i in range(8):
        region = y[H // 4: 3 * H // 4, i * bw + bw // 4: (i + 1) * bw - bw // 4]
        print(f"bar {i}: Y mean {region.mean():6.1f}  min {region.min():3d}  max {region.max():3d}")


if __name__ == "__main__":
    main()
