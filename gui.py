#!/usr/bin/env python3
"""
Simple desktop window for SuperBand e-badges (BG02, BJ-1, ...).

Lets people upload a picture, GIF or MJPEG video to their badge without
touching the command line. It reuses the BLE code in localupload.py; this file
adds the window, a live round preview, and drag/zoom positioning.

Run:  python gui.py      (Windows: py gui.py, or double-click it)
"""
import asyncio, io, logging, os, queue, re, threading
import tkinter as tk
from tkinter import ttk, filedialog, colorchooser, messagebox
from PIL import Image, ImageDraw, ImageSequence, ImageTk

import localupload as lu
import mkvideo
from localupload import b27

FILE_TYPES = [
    ("Images, GIFs and videos", "*.jpg *.jpeg *.png *.bmp *.webp *.gif *.avi"),
    ("Images", "*.jpg *.jpeg *.png *.bmp *.webp"),
    ("Animated GIF", "*.gif"),
    ("MJPEG AVI video", "*.avi"),
]
CHUNK_RE = re.compile(r"sent chunk (\d+)/(\d+)")
PREVIEW = 220          # preview size in pixels on screen
ZOOM_MIN, ZOOM_MAX = 0.2, 5.0


# ---- media helpers -----------------------------------------------------------
def avi_frames(data):
    """Split an MJPEG AVI into its JPEG frames and read its frame rate."""
    frames, i = [], 0
    while True:
        a = data.find(b"\xff\xd8", i)
        if a < 0:
            break
        b = data.find(b"\xff\xd9", a)
        if b < 0:
            break
        frames.append(data[a:b + 2])
        i = b + 2
    fps = 10
    k = data.find(b"avih")
    if k >= 0:
        usec = int.from_bytes(data[k + 8:k + 12], "little")
        if usec:
            fps = max(1, round(1_000_000 / usec))
    return frames, fps


def load_source(path):
    """Return (frames, fps, is_video). Still images have fps=None."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".avi":
        jpgs, fps = avi_frames(open(path, "rb").read())
        return [Image.open(io.BytesIO(j)).convert("RGB") for j in jpgs], fps, True
    im = Image.open(path)
    if getattr(im, "n_frames", 1) > 1:
        frames, durs = [], []
        for f in ImageSequence.Iterator(im):
            frames.append(f.convert("RGBA"))
            durs.append(f.info.get("duration", 100) or 100)
        return frames, max(1, round(1000 / (sum(durs) / len(durs)))), True
    return [im.convert("RGBA")], None, False


def round_mask(img):
    """Black out everything outside the round screen, like the badge shows it."""
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, img.width - 1, img.height - 1), fill=255)
    out = Image.new("RGB", img.size, (0, 0, 0))
    out.paste(img, mask=mask)
    return out


def render(img, w, h, fit, zoom, ox, oy, bg):
    """Place one frame on a w x h screen filled with the bg colour (RGB tuple).
    fit: crop (fill) | pad (letterbox) | custom (free zoom, 100% = fill);
    zoom multiplies that base size;
    ox/oy shift the picture as a fraction of the screen width/height.
    Transparent parts of the frame show the bg colour."""
    sw, sh = img.size
    if fit == "pad":
        base = min(w / sw, h / sh)
    else:                       # crop, and custom starts from the same size
        base = max(w / sw, h / sh)
    s = base * zoom
    nw, nh = max(1, round(sw * s)), max(1, round(sh * s))
    out = Image.new("RGB", (w, h), bg)
    small = img.resize((nw, nh), Image.LANCZOS)
    pos = (round((w - nw) / 2 + ox * w), round((h - nh) / 2 + oy * h))
    out.paste(small, pos, small if small.mode == "RGBA" else None)
    return out


def build_output(frames, fps, is_video, w, h, quality, opts):
    """Render + encode every frame. Returns (bytes, file_type, description)."""
    jpgs = []
    for f in frames:
        buf = io.BytesIO()
        render(f, w, h, **opts).save(buf, "JPEG", quality=quality)
        jpgs.append(buf.getvalue())
    if not is_video:
        return jpgs[0], b27.FILETYPE_IMAGE, "image"
    mkvideo.W, mkvideo.H = w, h
    return mkvideo.build_avi(jpgs, fps=fps), b27.FILETYPE_VIDEO, f"{len(jpgs)} frames @ {fps} fps"


# ---- BLE tasks (run in a worker thread) ---------------------------------------
class QueueLogHandler(logging.Handler):
    """Forward localupload's log lines to the window (thread-safe via a queue)."""
    def __init__(self, q):
        super().__init__()
        self.q = q

    def emit(self, record):
        self.q.put(("log", record.getMessage()))


async def connect():
    client, link = await lu.find_device(180, False, lu.EXPECT_MAC)
    if client is None:
        raise RuntimeError("Badge not found. Is it on, close by, and is the phone app closed?")
    wid, size, free = await lu.init_session(link)
    return client, link, (wid or b27.DEFAULT_WATCH_ID), (size or (240, 240)), free


async def task_info(q):
    client, link, wid, size, free = await connect()
    try:
        q.put(("info", size, free))
    finally:
        await client.disconnect()


async def task_upload(q, path, quality, opts):
    client, link, wid, size, free = await connect()
    try:
        q.put(("info", size, free))
        w, h = size
        q.put(("status", "Badge found. Preparing file..."))
        frames, fps, is_video = load_source(path)
        data, ftype, desc = build_output(frames, fps, is_video, w, h, quality, opts)
        total = len(b27.build_blob(data))
        q.put(("log", f"{os.path.basename(path)}: {desc}, {total // 1024} KB"))
        if free is not None and total > free:
            q.put(("done", False, f"Too big: {total // 1024} KB, but only {free // 1024} KB free. "
                                  "Lower the quality and try again."))
            return
        q.put(("status", "Uploading... keep the badge close."))
        ok = await lu.do_upload(link, data, ftype, wid, free)
        q.put(("done", ok, "Done! Look at your badge." if ok else "Upload failed. See the log below."))
    finally:
        await client.disconnect()


# ---- window ------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SuperBand Badge Uploader")
        self.resizable(False, False)
        self.q = queue.Queue()
        self.busy = False

        lu.log.addHandler(QueueLogHandler(self.q))
        lu.log.setLevel(logging.INFO)

        pad = {"padx": 10, "pady": 4}
        main = ttk.Frame(self, padding=12)
        main.grid()

        # badge
        box = ttk.LabelFrame(main, text="1. Badge", padding=8)
        box.grid(row=0, column=0, sticky="ew", **pad)
        self.badge_lbl = ttk.Label(box, text="Not connected yet", width=46)
        self.badge_lbl.grid(row=0, column=0, sticky="w")
        self.check_btn = ttk.Button(box, text="Connect", command=self.on_check)
        self.check_btn.grid(row=0, column=1, padx=(8, 0))

        # file
        box = ttk.LabelFrame(main, text="2. File", padding=8)
        box.grid(row=1, column=0, sticky="ew", **pad)
        self.path = tk.StringVar()
        ttk.Entry(box, textvariable=self.path, width=40).grid(row=0, column=0, sticky="w")
        ttk.Button(box, text="Choose...", command=self.on_browse).grid(row=0, column=1, padx=(8, 0))

        # options
        box = ttk.LabelFrame(main, text="3. Options", padding=8)
        box.grid(row=2, column=0, sticky="ew", **pad)
        self.fit = tk.StringVar(value="crop")
        ttk.Radiobutton(box, text="Fill the screen (crop edges)", variable=self.fit,
                        value="crop").grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(box, text="Full picture (letterbox)", variable=self.fit,
                        value="pad").grid(row=1, column=0, sticky="w")
        zrow = ttk.Frame(box)
        zrow.grid(row=2, column=0, sticky="w")
        ttk.Radiobutton(zrow, text="Custom zoom", variable=self.fit,
                        value="custom").grid(row=0, column=0, sticky="w")
        self.zoom_pct = tk.IntVar(value=100)
        self.zoom_scale = ttk.Scale(zrow, from_=10, to=1000, variable=self.zoom_pct, length=150,
                                    command=lambda v: self.zoom_pct.set(int(float(v))))
        self.zoom_scale.grid(row=0, column=1, padx=6)
        self.zoom_lbl = ttk.Label(zrow, text="100%", width=5)
        self.zoom_lbl.grid(row=0, column=2)
        self.zoom_scale.state(["disabled"])
        crow = ttk.Frame(box)
        crow.grid(row=3, column=0, sticky="w", pady=(4, 0))
        ttk.Label(crow, text="Background colour:").grid(row=0, column=0)
        self.bg = tk.StringVar(value="#000000")
        self.bg_btn = tk.Button(crow, width=3, bg="#000000", activebackground="#000000",
                                relief="solid", bd=1, command=self.on_pick_bg)
        self.bg_btn.grid(row=0, column=1, padx=6)
        ttk.Label(crow, text="(shows through transparent GIFs/PNGs)",
                  foreground="gray").grid(row=0, column=2)
        qrow = ttk.Frame(box)
        qrow.grid(row=4, column=0, sticky="w", pady=(6, 0))
        ttk.Label(qrow, text="Quality:").grid(row=0, column=0)
        self.quality = tk.IntVar(value=80)
        ttk.Scale(qrow, from_=30, to=95, variable=self.quality, length=200,
                  command=lambda v: self.q_lbl.config(text=f"{int(float(v))}")).grid(row=0, column=1, padx=6)
        self.q_lbl = ttk.Label(qrow, text="80", width=3)
        self.q_lbl.grid(row=0, column=2)
        ttk.Label(box, text="Lower quality = smaller file. Lower it if the file doesn't fit.",
                  foreground="gray").grid(row=5, column=0, sticky="w")

        # upload
        self.upload_btn = ttk.Button(main, text="Upload to badge", command=self.on_upload)
        self.upload_btn.grid(row=3, column=0, sticky="ew", **pad)
        prow = ttk.Frame(main)
        prow.grid(row=4, column=0, sticky="ew", **pad)
        self.progress = ttk.Progressbar(prow, length=330, maximum=100)
        self.progress.grid(row=0, column=0)
        self.pct_lbl = ttk.Label(prow, text="0%", width=5, anchor="e")
        self.pct_lbl.grid(row=0, column=1, padx=(6, 0))
        self.warn_lbl = tk.Label(prow, text="", fg="#c00000", font=("Segoe UI", 9, "bold"),
                                 wraplength=380, justify="left")
        self.warn_lbl.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.status = ttk.Label(main, text="Close the phone app or turn off phone Bluetooth first.")
        self.status.grid(row=5, column=0, sticky="w", **pad)

        # log
        self.log_txt = tk.Text(main, height=7, width=52, state="disabled", font=("Consolas", 8))
        self.log_txt.grid(row=6, column=0, **pad)

        # preview
        box = ttk.LabelFrame(main, text="Preview", padding=8)
        box.grid(row=0, column=1, rowspan=7, sticky="n", **pad)
        self.canvas = tk.Canvas(box, width=PREVIEW, height=PREVIEW, bg="#202020",
                                highlightthickness=0, cursor="fleur")
        self.canvas.grid(row=0, column=0)
        self.canvas.create_text(PREVIEW // 2, PREVIEW // 2, text="Choose a file\nto see it here",
                                fill="gray", justify="center")
        ttk.Label(box, text="Drag to move, scroll to zoom", foreground="gray").grid(row=1, column=0, pady=(4, 0))
        ttk.Button(box, text="Reset position", command=self.reset_view).grid(row=2, column=0, pady=(4, 0))
        self.size_lbl = ttk.Label(box, text="", justify="center")
        self.size_lbl.grid(row=3, column=0, pady=(6, 0))

        self.canvas.bind("<ButtonPress-1>", self.on_drag_start)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", lambda e: self.schedule_preview())
        self.canvas.bind("<MouseWheel>", self.on_wheel)                 # Windows / macOS
        self.canvas.bind("<Button-4>", lambda e: self.zoom_by(1.1))     # Linux
        self.canvas.bind("<Button-5>", lambda e: self.zoom_by(1 / 1.1))

        self.disp = None          # display size once the badge is connected
        self.free = None
        self.src_path, self.src = None, None   # cached (frames, fps, is_video)
        self.zoom, self.ox, self.oy = 1.0, 0.0, 0.0
        self.frames, self.frame_ms, self.frame_i = [], 100, 0
        self.anim_job = self.preview_job = None
        self.path.trace_add("write", lambda *a: self.on_new_file())
        for var in (self.bg, self.quality):
            var.trace_add("write", lambda *a: self.schedule_preview())
        self.fit.trace_add("write", lambda *a: self.on_fit_change())
        self.zoom_pct.trace_add("write", lambda *a: self.on_zoom_pct())

        self.uploading = False
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self.poll)

    # ---- actions -----------------------------------------------------------
    def opts(self):
        c = self.bg.get()
        return {"fit": self.fit.get(), "zoom": self.zoom, "ox": self.ox, "oy": self.oy,
                "bg": tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))}

    def on_pick_bg(self):
        rgb, hexc = colorchooser.askcolor(color=self.bg.get(), title="Background colour")
        if hexc:
            self.bg.set(hexc)
            self.bg_btn.config(bg=hexc, activebackground=hexc)

    def on_browse(self):
        p = filedialog.askopenfilename(title="Choose an image, GIF or video", filetypes=FILE_TYPES)
        if p:
            self.path.set(p)

    def on_check(self):
        self.start(task_info(self.q), "Looking for the badge...")

    def on_upload(self):
        p = self.path.get().strip()
        if not p or not os.path.isfile(p):
            self.status.config(text="Choose a file first.")
            return
        self.set_progress(0)
        self.uploading = True
        self.warn_lbl.config(text="Uploading: do NOT turn off the badge or the PC, "
                                  "and keep them close until it finishes.")
        self.start(task_upload(self.q, p, int(self.quality.get()), self.opts()),
                   "Looking for the badge...")

    def set_progress(self, pct):
        self.progress["value"] = pct
        self.pct_lbl.config(text=f"{int(pct)}%")

    def on_close(self):
        if self.uploading and not messagebox.askyesno(
                "Upload in progress",
                "The upload is still running. Closing now can leave the badge "
                "with a broken picture.\n\nClose anyway?"):
            return
        self.destroy()

    def start(self, coro, msg):
        if self.busy:
            coro.close()
            return
        self.busy = True
        self.check_btn.state(["disabled"])
        self.upload_btn.state(["disabled"])
        self.status.config(text=msg)
        self.badge_lbl.config(text="Looking for the badge...")

        def worker():
            try:
                asyncio.run(coro)
            except Exception as e:
                self.q.put(("done", False, f"Error: {e}"))
            finally:
                self.q.put(("idle",))
        threading.Thread(target=worker, daemon=True).start()

    # ---- positioning -------------------------------------------------------
    def on_drag_start(self, e):
        self.drag = (e.x, e.y)

    def on_drag(self, e):
        if not self.src:
            return
        dx, dy = e.x - self.drag[0], e.y - self.drag[1]
        self.drag = (e.x, e.y)
        self.ox += dx / PREVIEW
        self.oy += dy / PREVIEW
        self.quick_preview()

    def on_fit_change(self):
        """Switching modes starts from that mode's default size."""
        custom = self.fit.get() == "custom"
        self.zoom_scale.state(["!disabled"] if custom else ["disabled"])
        self.zoom = 1.0
        if self.zoom_pct.get() != 100:
            self.zoom_pct.set(100)          # triggers on_zoom_pct
        self.schedule_preview()

    def on_zoom_pct(self):
        pct = self.zoom_pct.get()
        self.zoom_lbl.config(text=f"{pct}%")
        if self.fit.get() == "custom":
            self.zoom = pct / 100
            if self.src:
                self.quick_preview()
            self.schedule_preview()

    def on_wheel(self, e):
        self.zoom_by(1.1 if e.delta > 0 else 1 / 1.1)

    def zoom_by(self, factor):
        if not self.src:
            return
        if self.fit.get() == "custom":       # keep the slider in sync
            pct = round(min(1000, max(10, self.zoom_pct.get() * factor)))
            self.zoom_pct.set(pct)           # triggers on_zoom_pct
            return
        self.zoom = min(ZOOM_MAX, max(ZOOM_MIN, self.zoom * factor))
        self.quick_preview()
        self.schedule_preview()

    def reset_view(self):
        self.zoom, self.ox, self.oy = 1.0, 0.0, 0.0
        if self.zoom_pct.get() != 100:
            self.zoom_pct.set(100)
        self.schedule_preview(delay=0)

    # ---- preview -----------------------------------------------------------
    def on_new_file(self):
        self.ox, self.oy = 0.0, 0.0
        self.zoom = self.zoom_pct.get() / 100 if self.fit.get() == "custom" else 1.0
        self.src = None
        self.schedule_preview()

    def schedule_preview(self, delay=400):
        """Rebuild the full preview shortly after the last change (debounced)."""
        if self.preview_job:
            self.after_cancel(self.preview_job)
        self.preview_job = self.after(delay, self.build_preview)

    def quick_preview(self):
        """While dragging/zooming: redraw just the current frame, fast."""
        frames = self.src[0]
        f = frames[self.frame_i % len(frames)]
        im = render(f, PREVIEW, PREVIEW, **self.opts())
        self.stop_anim()
        self.quick_img = ImageTk.PhotoImage(round_mask(im))
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.quick_img)

    def build_preview(self):
        self.preview_job = None
        p = self.path.get().strip()
        if not p or not os.path.isfile(p):
            return
        try:
            if self.src is None or self.src_path != p:
                self.src, self.src_path = load_source(p), p
            frames, fps, is_video = self.src
            w, h = self.disp or (360, 360)
            data, ftype, desc = build_output(frames, fps, is_video, w, h,
                                             int(self.quality.get()), self.opts())
        except Exception as e:
            self.src = None
            self.size_lbl.config(text=f"Can't read this file:\n{e}")
            return
        jpgs, fps = avi_frames(data) if ftype == b27.FILETYPE_VIDEO else ([data], 1)
        self.frames = []
        for j in jpgs:
            im = Image.open(io.BytesIO(j)).convert("RGB").resize((PREVIEW, PREVIEW), Image.LANCZOS)
            self.frames.append(ImageTk.PhotoImage(round_mask(im)))
        self.frame_ms, self.frame_i = int(1000 / fps), 0
        total = len(b27.build_blob(data))
        txt = f"{total // 1024} KB"
        if self.free is not None:
            txt += f" of {self.free // 1024} KB free\n" + ("Fits!" if total <= self.free
                                                          else "Too big, lower the quality")
        elif self.disp is None:
            txt += " (estimated for a 360x360\nscreen; click Connect for\nan exact size)"
        self.size_lbl.config(text=txt)
        self.stop_anim()
        self.show_frame()

    def stop_anim(self):
        if self.anim_job:
            self.after_cancel(self.anim_job)
            self.anim_job = None

    def show_frame(self):
        if not self.frames:
            return
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.frames[self.frame_i])
        if len(self.frames) > 1:
            self.frame_i = (self.frame_i + 1) % len(self.frames)
            self.anim_job = self.after(self.frame_ms, self.show_frame)

    # ---- UI updates (main thread) --------------------------------------------
    def poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.write_log(msg[1])
                    m = CHUNK_RE.search(msg[1])
                    if m:
                        self.set_progress(100 * int(m.group(1)) / int(m.group(2)))
                elif kind == "info":
                    (w, h), free = msg[1], msg[2]
                    self.disp, self.free = (w, h), free
                    free_txt = f"{free // 1024} KB free" if free is not None else "free space unknown"
                    self.badge_lbl.config(text=f"Badge found: {w}x{h} screen, {free_txt}")
                    self.status.config(text="Badge found.")
                    self.schedule_preview()
                elif kind == "status":
                    self.status.config(text=msg[1])
                elif kind == "done":
                    ok, text = msg[1], msg[2]
                    if ok:
                        self.set_progress(100)
                    self.status.config(text=text)
                    if self.badge_lbl.cget("text").startswith("Looking"):
                        self.badge_lbl.config(text="Not connected (badge not found)")
                elif kind == "idle":
                    self.busy = False
                    self.uploading = False
                    self.warn_lbl.config(text="")
                    self.check_btn.state(["!disabled"])
                    self.upload_btn.state(["!disabled"])
        except queue.Empty:
            pass
        self.after(100, self.poll)

    def write_log(self, line):
        self.log_txt.config(state="normal")
        self.log_txt.insert("end", line + "\n")
        self.log_txt.see("end")
        self.log_txt.config(state="disabled")


if __name__ == "__main__":
    App().mainloop()
