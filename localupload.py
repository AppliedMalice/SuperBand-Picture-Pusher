#!/usr/bin/env python3
"""
Fully-local image/video uploader for JieLi "SuperBand" e-badges (BG02, BJ-1).

NO manufacturer app, NO server, NO cloud. Everything is reconstructed from the
captured BajiProtocol traffic (SuperBand v2.1.25) and the decompiled gh3/qm2.

Channel: write 7e400002, notify 7e400003.  No crypto auth on this channel.

Flow (exactly as the app does it):
  1. connect (prefer cached CoreBluetooth UUID for this MAC)
  2. 'android pairing' announce (funcType18/sub10/02)
  3. confirm device by MAC over baji (funcType26/sub10 -> device MAC)
  4. query dial list (funcType32/sub3) -> watchId (device-reported, e.g. 5538)
  5. build blob = 4-byte-len header + file bytes
  6. START (funcType31/sub2) -> wait responseCode 1000 (ready)
  7. ACK-paced DATA chunks (5000B): index(2)+chunk+sum4 ; wait 1000+N each
  8. COMPLETE (funcType31/sub3 = sum4 of blob) -> wait responseCode 2 (success)

Usage:
  localupload.py info                          # query device + dial list only
  localupload.py image  <path.jpg|png|...>     # encode to 240x240 JPEG + upload
  localupload.py video  <path.avi|path.gif>    # upload an mjpeg AVI (a GIF is converted)
  localupload.py batch  <folder>               # slideshow: cycle a folder of images (as video)
  localupload.py replay <file> <image|video>   # send bytes verbatim (no re-encode)
Options:
  --fit MODE    crop (default, aspect-preserving center-crop to square) |
                pad (letterbox) | stretch (distort). Display is ROUND 240x240.
  --circle      paint the (invisible) corners black for a clean round look
  --quality Q   JPEG quality for image/batch encode (default 85)
  --secs N      batch: seconds each image is shown (default 3.0)
  --fps N       batch: slideshow frame rate (default 3)
  --raw         send the file bytes unchanged (image mode; skips resize/crop)
  --mac M       target a specific badge by MAC (XX:XX:..); also via $BADGE_MAC.
                If unset, the strongest SuperBand badge in range is used.
  --name N      badge advert name to look for (default: any of NAME_FILTERS,
                i.e. BG02 or BJ-1)
  --mtu N       ATT write chunk size (default 180; auto-clamped to MTU)
  --wr          use write-with-response
  -v            verbose

NOTE: the badge accepts ONE BLE connection. Close the phone app / turn its
Bluetooth off (or power-cycle the badge) before running, or START is refused.
"""
import asyncio, sys, io, json, logging, os

sys.path.insert(0, os.path.dirname(__file__))
from jlbadge import baji27 as b27
from bleak import BleakScanner, BleakClient

CHAN4_UUID = "7e400004-b5a3-f393-e0a9-e50e24dcca9d"
# Optional target MAC. Leave unset to use the strongest SuperBand badge found.
# Set via `--mac XX:XX:XX:XX:XX:XX` or the BADGE_MAC environment variable.
EXPECT_MAC = (os.environ.get("BADGE_MAC") or "").strip() or None
NAME_FILTERS = ("BG02", "BJ-1")   # known SuperBand badge advert names
CACHE = os.path.join(os.path.dirname(__file__), ".badge_cache.json")
log = logging.getLogger("localupload")

MARKER_OK_CODES = {2}


def mac_query():
    return b27.build(26, 10, b"")          # cd00051a010a0000 -> payload = 6-byte MAC


# Captured constant ACKs the app sends for each device query-response (command
# from device -> app must ack).  qm2.w: DC 0005 <ft> <sub> <key0> <key1> 01.
ACK_MAP = {
    (26, 0x0a): bytes.fromhex("dc00051a0a000e01"),
    (26, 0x0c): bytes.fromhex("dc00051a0c000d01"),
    (26, 0x1c): bytes.fromhex("dc00051a1c000e01"),
    (32, 0x02): bytes.fromhex("dc00052002002801"),
    (32, 0x03): bytes.fromhex("dc00052003001201"),
    (32, 0x04): bytes.fromhex("dc00052004001001"),
    (32, 0x01): bytes.fromhex("dc00052001000c01"),
}

# Fixed init commands from the capture (connect -> just before START).
INIT_FIXED = [
    ("set_time",     bytes.fromhex("cd000912010100046b0f0e5d")),  # 18/1
    ("system_type",  bytes.fromhex("cd00061201ff000101")),       # 18/ff
    ("language",     bytes.fromhex("cd0006120115000101")),       # 18/15
]
# Queries whose responses we ack (funcType, subCmd, send-bytes)
INIT_QUERIES = [
    (26, 0x0a, b27.build(26, 0x0a, b"")),   # MAC
    (26, 0x0c, b27.build(26, 0x0c, b"")),   # model string
    (26, 0x1c, b27.build(26, 0x1c, b"")),   # capability bitmap  <-- important
    (26, 0x10, b27.build(26, 0x10, b"")),   # hardware info
    (32, 0x02, b27.display_info_query()),   # display info
    (32, 0x03, b27.dial_list_query()),      # dial list -> watchId
    (32, 0x04, b27.build(32, 0x04, b"")),   # free space
]


def _cache_get(mac):
    try:
        return json.load(open(CACHE)).get(mac.lower())
    except Exception:
        return None


def _cache_put(mac, cbuuid):
    try:
        d = json.load(open(CACHE))
    except Exception:
        d = {}
    d[mac.lower()] = cbuuid
    try:
        json.dump(d, open(CACHE, "w"))
    except Exception:
        pass


def encode_image(path, w, h, quality=85, fit="crop", circle=False):
    """Prepare a photo for the badge's ROUND 240x240 display.
      fit="crop"    aspect-preserving center-crop to square (default) -- fills
                    the circle, trims overflow edges; nothing is squished.
      fit="pad"     scale whole image to fit, black letterbox bars.
      fit="stretch" distort to 240x240 (old behavior).
    circle=True paints the (invisible) corners black for a clean round look.
    Output = baseline JPEG, matching the app's watch_theme_jpeg."""
    from PIL import Image, ImageOps, ImageDraw
    im = Image.open(path).convert("RGB")
    if fit == "pad":
        im = ImageOps.pad(im, (w, h), method=Image.LANCZOS, color=(0, 0, 0), centering=(0.5, 0.5))
    elif fit == "stretch":
        im = im.resize((w, h), Image.LANCZOS)
    else:  # crop (default)
        im = ImageOps.fit(im, (w, h), method=Image.LANCZOS, centering=(0.5, 0.5))
    if circle:
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, w - 1, h - 1], fill=255)
        bg = Image.new("RGB", (w, h), (0, 0, 0))
        bg.paste(im, (0, 0), mask)
        im = bg
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def build_slideshow(folder, w, h, secs=3.0, fps=3, quality=80, fit="crop", circle=False):
    """Build one MJPEG AVI that cycles through every image in `folder`, each
    held for `secs` seconds. The badge has a single custom slot, so this is how
    you show a rotating gallery of your own images."""
    import mkvideo
    exts = (".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp")
    paths = sorted(p for p in (os.path.join(folder, f) for f in os.listdir(folder))
                   if p.lower().endswith(exts) and os.path.isfile(p))
    if not paths:
        raise SystemExit(f"no images found in {folder}")
    hold = max(1, int(round(secs * fps)))
    frames = []
    for p in paths:
        jpg = encode_image(p, w, h, quality, fit=fit, circle=circle)
        frames.extend([jpg] * hold)
    return mkvideo.build_avi(frames, fps=fps), len(paths), len(frames)



def gif_to_avi(path, w, h, quality=85, fit="crop"):
    """Convert an animated GIF into an MJPEG AVI at the badge's display size.
    Keeps every frame and derives the frame rate from the GIF's frame delays."""
    import mkvideo
    from PIL import Image, ImageSequence
    mkvideo.W, mkvideo.H = w, h
    frames, durs = [], []
    for f in ImageSequence.Iterator(Image.open(path)):
        f = f.convert("RGBA")
        bg = Image.new("RGB", f.size, (0, 0, 0))
        bg.paste(f, mask=f.split()[3])
        if fit == "pad":
            bg.thumbnail((w, h), Image.LANCZOS)
            canvas = Image.new("RGB", (w, h), (0, 0, 0))
            canvas.paste(bg, ((w - bg.width) // 2, (h - bg.height) // 2))
            bg = canvas
        else:
            s = min(bg.size)
            l, t = (bg.width - s) // 2, (bg.height - s) // 2
            bg = bg.crop((l, t, l + s, t + s)).resize((w, h), Image.LANCZOS)
        buf = io.BytesIO()
        bg.save(buf, "JPEG", quality=quality)
        frames.append(buf.getvalue())
        durs.append(f.info.get("duration", 100) or 100)
    fps = max(1, round(1000 / (sum(durs) / len(durs))))
    return mkvideo.build_avi(frames, fps=fps), len(frames), fps

class BajiLink:
    def __init__(self, client, mtu_chunk=180, verbose=False):
        self.c = client
        self.mtu = mtu_chunk
        self.dec = b27.Decoder()
        self.q = asyncio.Queue()
        self.verbose = verbose

    def _mk_cb(self, chan):
        dec = b27.Decoder()
        def cb(_ch, data):
            for tup in dec.feed(bytes(data)):
                f, v, s, p = tup
                log.debug("   <<[%s] ft=%s ver=%s sub=%s payload=%s", chan, f, v, s, p.hex())
                self.q.put_nowait(tup)
        return cb

    async def start(self):
        await self.c.start_notify(b27.NOTIFY_UUID, self._mk_cb("03"))   # 7e400003
        try:
            await self.c.start_notify(CHAN4_UUID, self._mk_cb("04"))    # 7e400004
        except Exception as e:
            log.info("note: could not subscribe 7e400004: %s", e)

    RESPONSE = False   # toggled via --wr

    async def send(self, frame, pace=0.006):
        for i in range(0, len(frame), self.mtu):
            await self.c.write_gatt_char(b27.WRITE_UUID, frame[i:i + self.mtu], response=self.RESPONSE)
            if pace:
                await asyncio.sleep(pace)

    def drain(self):
        out = []
        while not self.q.empty():
            out.append(self.q.get_nowait())
        return out

    async def wait_reply(self, func=None, sub=None, timeout=5.0):
        """wait for a specific (func,sub) tuple; returns payload or None."""
        import time
        end = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = end - asyncio.get_event_loop().time()
            if remaining <= 0:
                return None
            try:
                f, v, s, p = await asyncio.wait_for(self.q.get(), remaining)
            except asyncio.TimeoutError:
                return None
            if (func is None or f == func) and (sub is None or s == sub):
                return p

    async def wait_status(self, timeout=8.0):
        """wait for a theme status notification (funcType32/sub1); return int code."""
        p = await self.wait_reply(func=b27.FT_THEME_STATUS, sub=1, timeout=timeout)
        if p is None:
            return None
        return int.from_bytes(p[-4:], "big") if len(p) >= 4 else None


async def find_device(mtu, verbose, expect_mac=None, names=NAME_FILTERS):
    """Find a SuperBand badge. If expect_mac is given (XX:XX:..), connect only to
    the one whose device-reported MAC matches; otherwise take the strongest
    `BG02`/SuperBand advert that answers and use its reported MAC."""
    expect = (expect_mac or "").replace(":", "").lower() or None
    cached = _cache_get(expect) if expect else None
    found = {}
    def cb(d, adv):
        found[d.address] = (d, adv)
    scanner = BleakScanner(detection_callback=cb)
    await scanner.start(); await asyncio.sleep(6.0); await scanner.stop()
    cands = []
    for addr, (d, adv) in found.items():
        nm = adv.local_name or d.name or ""
        if any(n.lower() in nm.lower() for n in names):
            cands.append((adv.rssi or -999, d, nm))
    cands.sort(key=lambda x: -x[0])
    # try the cached handle first (only meaningful when a MAC was specified)
    ordered = [c for c in cands if cached and c[1].address == cached] + \
              [c for c in cands if not (cached and c[1].address == cached)]
    for rssi, dev, nm in ordered:
        log.info("trying %s (%s, rssi %s)", dev.address, nm, rssi)
        client = BleakClient(dev)
        try:
            await client.connect()
            link = BajiLink(client, mtu, verbose)
            # clamp chunk size to the negotiated ATT MTU (robust on BlueZ/Linux,
            # where MTU may be smaller than macOS CoreBluetooth's default)
            try:
                negotiated = getattr(client, "mtu_size", 0) or 0
                if negotiated:
                    link.mtu = max(20, min(link.mtu, negotiated - 3))
                    log.info("negotiated MTU %d -> write chunk %d", negotiated, link.mtu)
            except Exception:
                pass
            await link.start()
            await link.send(b27.pair_cmd())
            # read the device's own MAC over baji (funcType26/sub10)
            p = None
            for _ in range(3):
                await link.send(mac_query())
                p = await link.wait_reply(func=26, sub=10, timeout=2.5)
                if p:
                    break
            got = p.hex() if p else ""
            if expect is None:
                if got:
                    _cache_put(got, dev.address)
                    log.info("connected to %s (baji MAC %s)", dev.address, got)
                    return client, link
                log.info("  no MAC reply, skipping")
            elif expect in got:
                _cache_put(expect, dev.address)
                log.info("confirmed target %s (baji MAC %s)", expect_mac, got)
                return client, link
            else:
                log.info("  not target (baji MAC reply=%s), skipping", got or "none")
            await client.disconnect()
        except Exception as e:
            log.info("  candidate failed: %s", e)
            try: await client.disconnect()
            except Exception: pass
    return None, None


async def init_session(link):
    """Replicate the app's connect->pre-START handshake, acking each device
    response exactly as the app does. Returns (watch_id, display_size, free_bytes)."""
    watch_id = None
    disp = None
    free = None
    for name, frame in INIT_FIXED:
        await link.send(frame)
        await asyncio.sleep(0.12)
    for ft, sub, frame in INIT_QUERIES:
        link.drain()
        await link.send(frame)
        p = await link.wait_reply(func=ft, sub=sub, timeout=2.5)
        if p is not None:
            ack = ACK_MAP.get((ft, sub))
            if ack:
                await link.send(ack, pace=0)
            if (ft, sub) == (32, 0x03):
                ids = b27.parse_dial_list(p)
                if ids:
                    watch_id = ids[0]
            if (ft, sub) == (32, 0x02):
                disp = b27.parse_display_size(p)
            if (ft, sub) == (26, 0x0c) and p:      # model string, e.g. 04 'BJ-1'
                link.model = p[1:1 + p[0]].decode("ascii", "ignore") or None
            if (ft, sub) == (32, 0x04) and 0 < len(p) <= 8:
                free = int.from_bytes(p, "big")    # free storage in bytes
        await asyncio.sleep(0.05)
    return watch_id, disp, free


async def get_watch_id(link):
    for _ in range(3):
        link.drain()
        await link.send(b27.dial_list_query())
        p = await link.wait_reply(func=b27.FT_DIAL, sub=b27.DIAL_LIST, timeout=3.0)
        if p:
            await link.send(ACK_MAP[(32, 0x03)], pace=0)
            ids = b27.parse_dial_list(p)
            if ids:
                return ids[0], p.hex()
    return None, None


async def get_display_size(link):
    await link.send(b27.display_info_query())
    p = await link.wait_reply(func=b27.FT_DIAL, sub=b27.DIAL_DISPLAY_INFO, timeout=3.0)
    if p:
        return b27.parse_display_size(p), p.hex()
    return None, None


async def do_upload(link, file_bytes, file_type, watch_id, free=None):
    blob = b27.build_blob(file_bytes)
    total = len(blob)
    if free is not None and total > free:
        log.error("file does not fit: %d B (%.0f KB) but the badge reports only %d B "
                  "(%.0f KB) free. Use a smaller file (e.g. lower --quality).",
                  total, total / 1024, free, free / 1024)
        return False
    nchunks = (total + b27.CHUNK - 1) // b27.CHUNK
    log.info("blob=%dB (header4 + file %dB) -> %d chunks of %d; watchId=%d fileType=%d",
             total, len(file_bytes), nchunks, b27.CHUNK, watch_id, file_type)

    link.drain()
    await link.send(b27.theme_start_file(watch_id, file_type, total))
    sent = 0
    while True:
        code = await link.wait_status(timeout=20.0)
        if code is None:
            log.error("timeout waiting for status (sent=%d/%d)", sent, nchunks)
            return False
        # ack each status notification like the app does
        await link.send(b27.STATUS_ACK, pace=0)
        if code == 2:
            log.info("responseCode 2 -> UPDATE SUCCESS")
            return True
        if 1000 <= code < 100000000:
            j = code - 1000
            if j != sent:
                log.error("sequence mismatch: device wants %d, we have sent %d", j, sent)
                return False
            if sent < nchunks:
                off = sent * b27.CHUNK
                chunk = blob[off:off + b27.CHUNK]
                idx = sent + 1                        # gh3: first index = 1
                await link.send(b27.theme_data(idx, chunk))
                sent += 1
                log.info("  sent chunk %d/%d (code was %d)", sent, nchunks, code)
            else:
                await link.send(b27.theme_complete(blob))
                log.info("  all %d chunks sent; COMPLETE sent (sum=%s)",
                         nchunks, b27._sum4(blob).hex())
        elif code in (1, 3, 4, 5, 6, 7, 8, 9):
            log.error("device error responseCode=%d", code)
            return False
        else:
            log.error("unexpected responseCode=%d", code)
            return False


async def run():
    verbose = "-v" in sys.argv
    logging.basicConfig(level=(logging.DEBUG if verbose else logging.INFO), format="%(message)s")
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    mode = args[0] if args else "info"
    def opt(name, default, cast):
        return cast(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default
    mtu = opt("--mtu", 180, int)
    quality = opt("--quality", 85, int)
    secs = opt("--secs", 3.0, float)      # batch: seconds per image
    fps_v = opt("--fps", 3, int)          # batch: slideshow frame rate
    fit = opt("--fit", "crop", str)       # crop | pad | stretch
    circle = "--circle" in sys.argv
    raw = "--raw" in sys.argv
    target_mac = opt("--mac", EXPECT_MAC, str)   # None => strongest SuperBand badge
    name = opt("--name", None, str)              # e.g. --name BJ-1
    names = (name,) if name else NAME_FILTERS

    if "--wr" in sys.argv:
        BajiLink.RESPONSE = True
        print("(using write-WITH-response)")
    client, link = await find_device(mtu, verbose, target_mac, names)
    if client is None:
        print("could not find/confirm a SuperBand badge" +
              (f" ({target_mac})" if target_mac else "")); return
    try:
        # full faithful handshake (acks device responses) -> primes upgrade mode
        wid, size, free = await init_session(link)
        print(f"display size: {size}")
        if free is not None:
            print(f"free space: {free} B ({free / 1024:.0f} KB)")
        print(f"watch/dial id: {wid}")
        if wid is None:
            wid = b27.DEFAULT_WATCH_ID
            print(f"  -> falling back to default watchId {wid}")
        w, h = size if size else (240, 240)

        if mode == "info":
            return

        if mode == "replay":
            path = args[1]; kind = args[2] if len(args) > 2 else "image"
            data = open(path, "rb").read()
            ft = b27.FILETYPE_VIDEO if kind == "video" else b27.FILETYPE_IMAGE
            print(f"REPLAY {path} ({len(data)}B) as {kind}")
            ok = await do_upload(link, data, ft, wid, free)
        elif mode == "image":
            path = args[1]
            data = open(path, "rb").read() if raw else encode_image(path, w, h, quality, fit, circle)
            how = "raw" if raw else f"{fit}{'+circle' if circle else ''} {w}x{h} jpeg q{quality}"
            print(f"IMAGE {path} -> {len(data)}B ({how})")
            ok = await do_upload(link, data, b27.FILETYPE_IMAGE, wid, free)
        elif mode == "batch":
            folder = args[1]
            data, nimg, nfr = build_slideshow(folder, w, h, secs=secs, fps=fps_v,
                                              quality=quality, fit=fit, circle=circle)
            print(f"BATCH {folder}: {nimg} images -> {nfr}-frame slideshow AVI {len(data)}B "
                  f"({secs}s each @ {fps_v}fps)")
            ok = await do_upload(link, data, b27.FILETYPE_VIDEO, wid, free)
        elif mode == "video":
            path = args[1]
            if path.lower().endswith(".gif"):
                data, nfr, gfps = gif_to_avi(path, w, h, quality, fit)
                print(f"VIDEO {path} -> GIF converted: {nfr} frames @ {gfps}fps, {w}x{h}, {len(data)}B")
            else:
                data = open(path, "rb").read()   # mjpeg AVI at the display size
                print(f"VIDEO {path} -> {len(data)}B (raw)")
            ok = await do_upload(link, data, b27.FILETYPE_VIDEO, wid, free)
        else:
            print("unknown mode", mode); return

        print("\n*** UPLOAD", "SUCCEEDED" if ok else "FAILED", "*** -- watch the badge screen.")
    finally:
        try: await client.disconnect()
        except Exception: pass


if __name__ == "__main__":
    asyncio.run(run())
