#!/usr/bin/env python3
"""Build a 240x240 Motion-JPEG AVI the BG02 badge accepts (matches the app's
videoCut/*.avi structure: vids/MJPG, BITMAPINFOHEADER 240x240x24, ~3fps).
No ffmpeg needed -- frames are JPEGs from PIL, muxed into RIFF/AVI by hand.

Usage: mkvideo.py <out.avi> [--fps N] [--frames N] [--demo]
"""
import sys, struct, io
from PIL import Image, ImageDraw, ImageFont

W = H = 240


def _fourcc(s):
    return s.encode("ascii")


def _chunk(cid, data):
    out = _fourcc(cid) + struct.pack("<I", len(data)) + data
    if len(data) & 1:
        out += b"\x00"   # pad to even
    return out


def build_avi(frames_jpeg, fps=3):
    usec = int(round(1_000_000 / fps))
    n = len(frames_jpeg)
    sugg = max((len(f) for f in frames_jpeg), default=0)

    avih = struct.pack("<IIIIIIIIIIIIII",
                       usec, 0, 0, 0x10,          # microsec/frame, maxbytes/s, pad, flags=HASINDEX
                       n, 0, 1,                    # total frames, initial, streams
                       sugg, W, H, 0, 0, 0, 0)     # buffer, w, h, reserved[4]
    strh = (_fourcc("vids") + _fourcc("mjpg")
            + struct.pack("<IHHIIIIIIiI", 0, 0, 0, 0, 1, fps, 0, n, sugg, -1, 0)
            + struct.pack("<hhhh", 0, 0, W, H))
    strf = struct.pack("<IiiHH", 40, W, H, 1, 24) + _fourcc("mjpg") + struct.pack("<IiiII", W * H * 3, 0, 0, 0, 0)
    strl = _chunk("LIST", _fourcc("strl") + _chunk("strh", strh) + _chunk("strf", strf))
    hdrl = _chunk("LIST", _fourcc("hdrl") + _chunk("avih", avih) + strl)

    movi_body = _fourcc("movi")
    idx = b""
    off = 4  # offset within movi LIST payload, after the 'movi' fourcc
    for f in frames_jpeg:
        pad = len(f) + (len(f) & 1)
        idx += _fourcc("00dc") + struct.pack("<III", 0x10, off, len(f))  # keyframe
        movi_body += _chunk("00dc", f)
        off += 8 + pad
    movi = _chunk("LIST", movi_body)
    idx1 = _chunk("idx1", idx)

    riff_payload = _fourcc("AVI ") + hdrl + movi + idx1
    return _fourcc("RIFF") + struct.pack("<I", len(riff_payload)) + riff_payload


def demo_frames(n=15):
    try:
        f1 = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 40)
        f2 = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 18)
    except Exception:
        f1 = ImageFont.load_default(); f2 = ImageFont.load_default()
    out = []
    for i in range(n):
        im = Image.new("RGB", (W, H), (10, 10, 40))
        d = ImageDraw.Draw(im)
        d.rectangle([0, 0, W - 1, H - 1], outline=(0, 230, 120), width=6)
        # moving ball
        x = 30 + int((W - 60) * (i / max(1, n - 1)))
        d.ellipse([x - 18, 150, x + 18, 186], fill=(255, 80, 80))
        d.text((40, 40), "LOCAL VIDEO", font=f1, fill=(255, 255, 255))
        d.text((70, 95), f"frame {i+1}/{n}", font=f2, fill=(160, 220, 255))
        buf = io.BytesIO(); im.save(buf, "JPEG", quality=80)
        out.append(buf.getvalue())
    return out


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "test.avi"
    fps = int(sys.argv[sys.argv.index("--fps") + 1]) if "--fps" in sys.argv else 3
    nf = int(sys.argv[sys.argv.index("--frames") + 1]) if "--frames" in sys.argv else 15
    frames = demo_frames(nf)
    data = build_avi(frames, fps=fps)
    open(out, "wb").write(data)
    print(f"wrote {out}: {len(frames)} frames, {fps}fps, {len(data)} bytes")
