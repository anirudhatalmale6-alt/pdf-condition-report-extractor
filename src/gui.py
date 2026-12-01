"""
ORBAS PDF Extractor - GUI.

Native Tkinter interface. Chosen for reliability and speed:
  * Instant startup, tiny footprint (no embedded browser / WebView2, no HTTP server).
  * Extraction runs on a background thread; the UI thread is never blocked, so the
    window can never go "Not Responding".
  * Clipboard uses the native Tk clipboard - instant, no subprocess / PowerShell.
No artificial progress delays. The extraction engine (extractor.py) is unchanged.
"""

import os
import re
import sys
import json
import queue
import shutil
import tempfile
import threading
import zipfile
import webbrowser

import tkinter as tk
from tkinter import ttk, filedialog, scrolledtext, font as tkfont

try:
    # Optional: enables OS-level drag-and-drop of a PDF onto the drop zone.
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _DND_AVAILABLE = True
except Exception:
    _DND_AVAILABLE = False

from .config import APP_NAME, VERSION, SUPPORTED_JURISDICTIONS as JURISDICTIONS, REPORT_TYPES, JSON_CONVERTER_URL
from .extractor import extract_pdf, detect_jurisdiction, classify_pdf_format
from .license import (
    validate_license,
    save_activation,
    load_activation,
    clear_activation,
    device_usage_text,
)

DEMO_KEYS = {"ORBAS-DEMO-2026", "ORBAS-TRIAL-2026", "ORBAS-NSW-VALID"}

# Brand palette (ORBAS: green #0a704e + yellow #fecf07)
BRAND_GREEN = "#0a704e"
BRAND_GREEN_DK = "#085a3e"
BRAND_YELLOW = "#fecf07"
BRAND_YELLOW_DK = "#e6b800"
# Primary UI accents map onto the brand colours.
BLUE = BRAND_GREEN      # headings / step badges
GREEN = BRAND_GREEN     # license / progress
ORANGE = BRAND_GREEN    # primary extract action
DARK = "#0f172a"
BG = "#f1f5f9"
CARD = "#ffffff"
MUTED = "#64748b"
BORDER = "#e2e8f0"
JSON_BG = "#020617"
JSON_FG = "#86efac"
OK_BG = "#f0fdf4"
OK_FG = "#166534"
ERR_BG = "#fef2f2"
ERR_FG = "#991b1b"

# Summary stat tiles: the fonts are chosen at runtime between these bounds so the
# widest value and caption fit their tile at any window size or display scaling.
STAT_FONT_MAX = 11
STAT_FONT_MIN = 7
STAT_CAP_MAX = 7
STAT_CAP_MIN = 6
# Tiles per row: eight across normally, folding to two rows of four when the card
# gets too narrow for eight to stay readable.
STAT_COLS_MAX = 8
STAT_COLS_MIN = 4

# Header lockup. assets/orbas_logo.png ships oversized (LOGO_MASTER_H tall) and is
# redrawn at LOGO_HEIGHT scaled by the display setting: Tk sizes text in points (so
# it grows with the display scaling) but images in raw pixels, so a fixed-size logo
# shrinks against everything around it.
#
# LOGO_HEIGHT went 60 -> 96 -> 72 -> 60 as the client judged it on screen, and the
# round trip is worth recording: the v3.7.14 complaint was "TM is not visible" at 60px,
# but that was the OLD low-resolution artwork rendering the mark as ~3px of solid ink,
# not the size. Redrawn from the current master, 60px puts 8px of ink in the mark -
# both strokes of the M and the gap under the T's arms resolve - so the size that read
# as too small then is legible now, and 72 and 96 both read as too big.
#
# 60 is a floor, not a preference: measured off the master, 56px drops the mark to 7px
# and 48px to 6px, where the M's middle vertex fills in. Going below it trades away the
# thing the client asked for in the first place. On their own machine, which reports
# 1.5x, this draws a 359x90 lockup with an 11px mark.
LOGO_HEIGHT = 60
LOGO_MASTER_H = 192   # the shipped master's real height; > 2x LOGO_HEIGHT on purpose
LOGO_MIN = 56
LOGO_MAX = 240
LOGO_GAP = 24     # breathing room between the lockup and the Refresh block


def _asset_path(name):
    """Resolve a bundled asset, both in dev and inside a PyInstaller build."""
    base = getattr(sys, "_MEIPASS", None)
    candidates = []
    if base:
        candidates.append(os.path.join(base, "assets", name))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "..", "assets", name))
    candidates.append(os.path.join(here, "assets", name))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _logo_target(scale):
    """Header lockup height in pixels for a display scaling of `scale`."""
    return max(LOGO_MIN, min(LOGO_MAX, int(round(LOGO_HEIGHT * scale))))


def _logo_bitmap(path, target):
    """The lockup master resized to `target` pixels tall, as an RGBA image.

    Pillow rather than Tk's integer zoom/subsample, so the trademark mark and the
    tagline stay clean at the in-between scalings Windows actually uses (125%,
    150%, 175%).
    """
    from PIL import Image

    with Image.open(path) as src:
        im = src.convert("RGBA")
    w = max(1, round(im.width * target / im.height))
    return im.resize((w, target), Image.LANCZOS)


def _enable_dpi_awareness():
    """Crisp text on Windows high-DPI displays."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class OrbasApp:
    def __init__(self, root):
        self.root = root
        self.pdf_path = None
        self.pdf_size_mb = None
        self.license_verified = False
        self.extracted_json = ""
        self.extracting = False
        self._queue = queue.Queue()
        self._stat_values = []
        self._stat_caps = []
        self._stat_specs = []
        self._stat_tiles = None
        self._stat_cols = STAT_COLS_MAX
        self._stat_fit = None
        self._stat_busy = False
        self._logo_path = None
        self._logo_lbl = None
        self._logo_aspect = None
        self._logo_h = None
        self._logo_busy = False
        self._logo_hdr = None
        self._logo_right = None

        root.title(f"{APP_NAME} PDF Extractor")
        root.geometry("1360x820")
        root.minsize(980, 680)
        root.configure(bg=BG)
        self._set_window_icon()

        self._init_style()
        self._build_ui()
        self._setup_dnd()
        self._poll_queue()
        # Re-validate a previously activated licence silently on every launch.
        self._start_silent_revalidation()

    def _set_window_icon(self):
        """App icon in the title bar / taskbar."""
        try:
            ico = _asset_path("orbas.ico")
            if ico and sys.platform == "win32":
                self.root.iconbitmap(ico)
            png = _asset_path("orbas_icon.png")
            if png:
                self._icon_img = tk.PhotoImage(file=png)
                self.root.iconphoto(True, self._icon_img)
        except Exception:
            pass

    # ---- styling -------------------------------------------------------
    def _init_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        ui = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
        self.font_ui = (ui, 11)
        self.font_bold = (ui, 11, "bold")
        self.font_h1 = (ui, 19, "bold")
        self.font_h2 = (ui, 12, "bold")
        self.font_small = (ui, 10)
        self.font_mono = ("Consolas" if sys.platform == "win32" else "DejaVu Sans Mono", 10)

        style.configure("Card.TFrame", background=CARD)
        style.configure("Bg.TFrame", background=BG)
        style.configure("TLabel", background=CARD, foreground=DARK, font=self.font_ui)
        style.configure("Bg.TLabel", background=BG, foreground=DARK, font=self.font_ui)
        style.configure("Muted.TLabel", background=CARD, foreground=MUTED, font=self.font_small)
        style.configure("H2.TLabel", background=CARD, foreground=DARK, font=self.font_h2)

        # Taller, roomier dropdowns (client asked for more height / better look).
        style.configure(
            "Orbas.TCombobox",
            font=self.font_ui,
            padding=(10, 8),
            arrowsize=16,
            relief="flat",
            fieldbackground="white",
            background="white",
            bordercolor="#cbd5e1",
            lightcolor="#cbd5e1",
            darkcolor="#cbd5e1",
        )
        style.map(
            "Orbas.TCombobox",
            fieldbackground=[("readonly", "white")],
            bordercolor=[("focus", BLUE)],
        )
        self.root.option_add("*TCombobox*Listbox.font", self.font_ui)
        self.root.option_add("*TCombobox*Listbox.background", "white")
        self.root.option_add("*TCombobox*Listbox.selectBackground", BLUE)
        style.configure("Orbas.Horizontal.TProgressbar", background=GREEN,
                        troughcolor=BORDER, thickness=8)

    def _accent_button(self, parent, text, color, command, big=False):
        """A flat coloured button (tk.Button gives us full colour control)."""
        btn = tk.Button(
            parent, text=text, command=command,
            bg=color, fg="white", activebackground=color, activeforeground="white",
            relief="flat", bd=0, cursor="hand2",
            font=(self.font_bold if big else self.font_ui),
            padx=(18 if big else 12), pady=(9 if big else 6),
        )
        return btn

    def _card(self, parent):
        outer = tk.Frame(parent, bg=BORDER)  # 1px border effect
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        return outer, inner

    def _step_header(self, parent, num, title, color):
        bar = tk.Frame(parent, bg=CARD)
        bar.pack(fill="x", padx=14, pady=(12, 6))
        circ = tk.Label(bar, text=str(num), bg=color, fg="white", font=self.font_bold,
                        width=2, height=1)
        circ.pack(side="left")
        tk.Label(bar, text=title, bg=CARD, fg=DARK, font=self.font_h2).pack(side="left", padx=8)

    def logo_scale(self):
        """The display scaling, as a multiple of Windows 100%.

        winfo_fpixels tracks Tk's own scaling factor, which is the knob that sizes
        every point-sized font in the window - so the lockup grows by exactly as
        much as the text beside it does.
        """
        try:
            return self.root.winfo_fpixels("1i") / 96.0
        except Exception:
            return 1.0

    def _logo_photo(self, target):
        """A tk.PhotoImage of the lockup, `target` pixels tall."""
        try:
            import base64
            from io import BytesIO

            im = _logo_bitmap(self._logo_path, target)
            buf = BytesIO()
            im.save(buf, "PNG")
            return tk.PhotoImage(data=base64.b64encode(buf.getvalue()))
        except Exception:
            # Pure-Tk fallback: subsample is integer-only, so this lands on the
            # nearest whole division of the master rather than exactly on target.
            try:
                n = max(1, round(LOGO_MASTER_H / max(1, target)))
                return tk.PhotoImage(file=self._logo_path).subsample(n)
            except Exception:
                return None

    def _load_logo(self):
        """The header lockup, drawn to suit the display's scaling."""
        self._logo_path = _asset_path("orbas_logo.png")
        if not self._logo_path:
            return None
        try:
            from PIL import Image

            with Image.open(self._logo_path) as m:
                self._logo_aspect = m.width / m.height
        except Exception:
            self._logo_aspect = None
        self._logo_h = _logo_target(self.logo_scale())
        return self._logo_photo(self._logo_h)

    def _fit_logo(self, event=None):
        """Shrink the lockup when the header is too narrow to hold it.

        Only bites on a narrow window at a high display scaling: at 175% in the
        980px minimum width the full-size lockup is ~95px wider than the room left
        beside the Refresh block, and would push it off the right edge.
        """
        if self._logo_busy or self._logo_lbl is None or not self._logo_aspect:
            return
        avail = (self._logo_hdr.winfo_width()
                 - self._logo_right.winfo_reqwidth() - LOGO_GAP)
        if avail <= 0:
            return                       # not laid out yet
        want = _logo_target(self.logo_scale())
        if want * self._logo_aspect > avail:
            want = max(LOGO_MIN, int(avail / self._logo_aspect))
        if want == self._logo_h:
            return
        self._logo_busy = True
        try:
            img = self._logo_photo(want)
            if img is not None:
                self._logo_img = img     # the app owns the only reference
                self._logo_lbl.configure(image=img)
                self._logo_h = want
        finally:
            self._logo_busy = False

    # ---- layout --------------------------------------------------------
    def _build_ui(self):
        # Header
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=18, pady=(14, 6))
        left = tk.Frame(header, bg=BG)
        left.pack(side="left")
        self._logo_img = self._load_logo()
        if self._logo_img is not None:
            self._logo_lbl = tk.Label(left, image=self._logo_img, bg=BG)
            self._logo_lbl.pack(anchor="w")
        else:
            tk.Label(left, text=APP_NAME, bg=BG, fg=BRAND_GREEN,
                     font=self.font_h1).pack(anchor="w")
        tk.Label(left, text="Extract rental condition report PDF data into structured JSON.",
                 bg=BG, fg=MUTED, font=self.font_small).pack(anchor="w", pady=(3, 0))

        rt = tk.Frame(header, bg=BG)
        rt.pack(side="right")
        self.refresh_btn = tk.Button(
            rt, text="↻  Refresh", command=self.on_refresh,
            bg=BRAND_YELLOW, fg=DARK, activebackground=BRAND_YELLOW_DK,
            activeforeground=DARK, relief="flat", bd=0, cursor="hand2",
            font=self.font_bold, padx=14, pady=7,
        )
        self.refresh_btn.pack(side="top", anchor="e")
        vrow = tk.Frame(rt, bg=BG)
        vrow.pack(side="top", anchor="e", pady=(6, 0))
        tk.Label(vrow, text=f"v{VERSION}", bg=BG, fg=DARK, font=self.font_bold).pack(side="right")
        tk.Label(vrow, text="Local PDF Extraction  ", bg=BG, fg=MUTED,
                 font=self.font_small).pack(side="right")

        self._logo_hdr, self._logo_right = header, rt
        header.bind("<Configure>", self._fit_logo)

        # Footer: copyright + Terms & Conditions (packed bottom before the body
        # so the body expands into the middle).
        footer = tk.Frame(self.root, bg=BG)
        footer.pack(side="bottom", fill="x", padx=18, pady=(0, 8))
        tk.Label(footer, text="© 2026 CodeNine Tech. All rights reserved.",
                 bg=BG, fg=MUTED, font=self.font_small).pack(side="left")
        terms = tk.Label(footer, text="Terms & Conditions", bg=BG, fg=BRAND_GREEN,
                         font=(self.font_small[0], self.font_small[1], "underline"),
                         cursor="hand2")
        terms.pack(side="right")
        terms.bind("<Button-1>",
                   lambda e: webbrowser.open("https://orbas.com.au/terms_conditions"))

        # Body: two columns
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=18, pady=(4, 16))
        # 40 / 60 split - a narrower controls column on the left, a wider JSON
        # output column on the right (no "uniform" group, so the weights set the
        # actual 40/60 ratio instead of forcing equal widths).
        body.columnconfigure(0, weight=40)
        body.columnconfigure(1, weight=60)
        body.rowconfigure(0, weight=1)

        left_col = tk.Frame(body, bg=BG)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 9))
        right_col = tk.Frame(body, bg=BG)
        right_col.grid(row=0, column=1, sticky="nsew", padx=(9, 0))

        # Enforce an exact 40/60 split at any window size. Grid "weight" only
        # divides *leftover* space, so on its own the ratio drifts with content
        # width; pinning each column's minsize to 40%/60% of the actual body
        # width keeps it precise whether the window is small or maximised.
        def _apply_split(event):
            total = event.width - 18  # minus the 9px gutter on each column
            if total < 200:
                return
            body.columnconfigure(0, minsize=int(total * 0.40), weight=40)
            body.columnconfigure(1, minsize=int(total * 0.60), weight=60)
        body.bind("<Configure>", _apply_split)

        self._build_left(left_col)
        self._build_right(right_col)

    def _build_left(self, outer):
        # Wrap the steps in a scrollable area so every step - including the
        # Extract button in step 4 - is always reachable, even on shorter
        # screens / smaller windows where the column would otherwise be clipped.
        canvas = tk.Canvas(outer, bg=BG, highlightthickness=0, bd=0)
        vsb = tk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self._left_canvas = canvas
        self._left_vsb = vsb

        inner = tk.Frame(canvas, bg=BG)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _sync_scrollregion(_=None):
            bbox = canvas.bbox("all")
            if not bbox:
                return
            canvas.configure(scrollregion=bbox)
            # Show the scrollbar only when the steps don't all fit; use the live
            # rendered content height (bbox) rather than the requested height,
            # which can be stale during resize.
            content_h = bbox[3] - bbox[1]
            need = content_h > canvas.winfo_height() + 2
            if need and not vsb.winfo_ismapped():
                vsb.pack(side="right", fill="y")
            elif not need and vsb.winfo_ismapped():
                vsb.pack_forget()

        def _on_configure(_=None):
            self.root.after_idle(_sync_scrollregion)

        inner.bind("<Configure>", _on_configure)
        canvas.bind("<Configure>", lambda e: (canvas.itemconfigure(win, width=e.width),
                                              _on_configure()))

        def _wheel(e):
            if e.num == 5 or getattr(e, "delta", 0) < 0:
                canvas.yview_scroll(1, "units")
            elif e.num == 4 or getattr(e, "delta", 0) > 0:
                canvas.yview_scroll(-1, "units")
            return "break"
        self._left_wheel = _wheel

        parent = inner  # all steps below pack into the scrollable frame

        # Step 1 - Select PDF
        c1o, c1 = self._card(parent)
        c1o.pack(fill="x", pady=(0, 10))
        self._step_header(c1, 1, "Select PDF File", BLUE)
        self.dz_bg = "#f8fafc"
        dz = tk.Frame(c1, bg=self.dz_bg, highlightbackground="#cbd5e1",
                      highlightcolor="#cbd5e1", highlightthickness=2, bd=0)
        dz.pack(fill="x", padx=14, pady=(0, 12))
        self.dropzone = dz
        inner = tk.Frame(dz, bg=self.dz_bg)
        inner.pack(pady=10)
        self.dz_icon = tk.Label(inner, text="\U0001F4C4", bg=self.dz_bg,
                                fg="#94a3b8", font=(self.font_ui[0], 20))
        self.dz_icon.pack(side="left", padx=(0, 12))
        txt = tk.Frame(inner, bg=self.dz_bg)
        txt.pack(side="left")
        self.dz_main = tk.Label(txt, text="Drag & drop your PDF here", bg=self.dz_bg,
                                fg=DARK, font=self.font_bold, anchor="w")
        self.dz_main.pack(anchor="w")
        self.dz_hint = tk.Label(txt, text="or use the Browse button (PDF or ZIP, up to 300 MB)",
                                bg=self.dz_bg, fg=MUTED, font=self.font_small, anchor="w")
        self.dz_hint.pack(anchor="w")
        self.browse_btn = self._accent_button(txt, "Browse PDF", DARK, self.on_browse)
        self.browse_btn.pack(anchor="w", pady=(8, 0))
        self.file_label = tk.Label(c1, text="No file selected.", bg=CARD, fg=MUTED,
                                   font=self.font_small, anchor="w", justify="left")
        self.file_label.pack(fill="x", padx=14, pady=(0, 14))

        # Step 2 - Jurisdiction & Doc type
        c2o, c2 = self._card(parent)
        c2o.pack(fill="x", pady=(0, 10))
        self._step_header(c2, 2, "Jurisdiction & Document Type", BLUE)
        row = tk.Frame(c2, bg=CARD)
        row.pack(fill="x", padx=14, pady=(0, 12))
        row.columnconfigure(0, weight=1)
        row.columnconfigure(1, weight=1)
        tk.Label(row, text="Jurisdiction", bg=CARD, fg=DARK, font=self.font_small).grid(
            row=0, column=0, sticky="w")
        tk.Label(row, text="Document Type", bg=CARD, fg=DARK, font=self.font_small).grid(
            row=0, column=1, sticky="w", padx=(8, 0))
        self.jur_var = tk.StringVar()
        jur_values = ["Auto Detect"] + [f"{code} - {name}" for code, name in JURISDICTIONS]
        self.jur_box = ttk.Combobox(row, textvariable=self.jur_var, values=jur_values,
                                    state="readonly", style="Orbas.TCombobox",
                                    font=self.font_ui, height=12)
        self.jur_box.current(0)
        self.jur_box.grid(row=1, column=0, sticky="ew", pady=(4, 0), ipady=3)
        self.doc_var = tk.StringVar()
        doc_values = [name for _, name in REPORT_TYPES]
        self.doc_box = ttk.Combobox(row, textvariable=self.doc_var, values=doc_values,
                                    state="readonly", style="Orbas.TCombobox",
                                    font=self.font_ui, height=12)
        self.doc_box.current(0)
        self.doc_box.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(4, 0), ipady=3)

        # Step 3 - License
        c3o, c3 = self._card(parent)
        c3o.pack(fill="x", pady=(0, 10))
        self._step_header(c3, 3, "Product Key Verification", GREEN)

        # Email address (used for licence activation)
        tk.Label(c3, text="Email address", bg=CARD, fg=DARK,
                 font=self.font_small).pack(anchor="w", padx=14)
        self.email_var = tk.StringVar()
        email_wrap = tk.Frame(c3, bg="#cbd5e1")
        email_wrap.pack(fill="x", padx=14, pady=(4, 0))
        self.email_entry = tk.Entry(email_wrap, textvariable=self.email_var,
                                    font=self.font_ui, relief="flat", bd=0,
                                    highlightthickness=0)
        self.email_entry.pack(fill="x", expand=True, padx=1, pady=1, ipady=7, ipadx=6)
        self.email_entry.bind("<KeyRelease>", self._on_key_typed)

        # Product key + Verify
        tk.Label(c3, text="Product key", bg=CARD, fg=DARK,
                 font=self.font_small).pack(anchor="w", padx=14, pady=(8, 0))
        lrow = tk.Frame(c3, bg=CARD)
        lrow.pack(fill="x", padx=14, pady=(4, 4))
        self.key_var = tk.StringVar()
        key_wrap = tk.Frame(lrow, bg="#cbd5e1")
        key_wrap.pack(side="left", fill="x", expand=True)
        self.key_entry = tk.Entry(key_wrap, textvariable=self.key_var, font=self.font_mono,
                                  relief="flat", bd=0, highlightthickness=0)
        self.key_entry.pack(fill="x", expand=True, padx=1, pady=1, ipady=8, ipadx=6)
        self.key_entry.bind("<Return>", lambda e: self.on_verify())
        self.key_entry.bind("<KeyRelease>", self._on_key_typed)
        self.verify_btn = self._accent_button(lrow, "Verify", GREEN, self.on_verify)
        self.verify_btn.pack(side="left", padx=(8, 0))
        self.lic_label = tk.Label(c3, text="Enter your email and product key (e.g. ORBAS-DEMO-2026).",
                                  bg=CARD, fg=MUTED, font=self.font_small, anchor="w",
                                  justify="left", wraplength=460)
        self.lic_label.pack(fill="x", padx=14, pady=(0, 12))

        # Step 4 - Extract
        c4o, c4 = self._card(parent)
        c4o.pack(fill="x")
        self._step_header(c4, 4, "Extract PDF", ORANGE)
        self.extract_btn = self._accent_button(c4, "Extract PDF", ORANGE, self.on_extract, big=True)
        self.extract_btn.configure(state="disabled", bg="#cbd5e1")
        self.extract_btn.pack(fill="x", padx=14, pady=(0, 6))
        # Inspection photos are embedded into the JSON (as compact JPEG) so the
        # converter can display them. Users can turn this off to keep the JSON
        # text-only when photos are not needed.
        self.embed_photos_var = tk.BooleanVar(value=True)
        self.embed_photos_chk = tk.Checkbutton(
            c4, text="Include inspection photos in JSON", variable=self.embed_photos_var,
            bg=CARD, fg=DARK, activebackground=CARD, selectcolor=CARD,
            font=self.font_small, anchor="w", highlightthickness=0, bd=0)
        self.embed_photos_chk.pack(fill="x", padx=12, pady=(0, 4))
        # The app is a digital-PDF extractor: scanned/image-only PDFs are
        # rejected at upload (see _set_pdf), so OCR is never exposed to the user
        # to avoid confusion. The OCR capability still exists in the engine and
        # can be re-enabled later; extraction here always runs digital-only.
        self.progress = ttk.Progressbar(c4, mode="indeterminate",
                                        style="Orbas.Horizontal.TProgressbar")
        self.status_label = tk.Label(c4, text="", bg=CARD, fg=MUTED, font=self.font_small,
                                     anchor="w", justify="left", wraplength=460)
        self.status_label.pack(fill="x", padx=14, pady=(0, 12))

        # Route the mouse wheel to the left scroll area whenever the pointer is
        # over any of the steps (the right-hand JSON box keeps its own wheel).
        self._bind_wheel_recursive(parent)
        self.root.after(0, self._left_canvas.event_generate, "<Configure>")

    def _bind_wheel_recursive(self, widget):
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            widget.bind(seq, self._left_wheel, add="+")
        for child in widget.winfo_children():
            self._bind_wheel_recursive(child)

    def _build_right(self, parent):
        co, c = self._card(parent)
        co.pack(fill="both", expand=True)

        top = tk.Frame(c, bg=CARD)
        top.pack(fill="x", padx=14, pady=(12, 6))
        htl = tk.Frame(top, bg=CARD)
        htl.pack(side="left")
        circ = tk.Label(htl, text="5", bg=GREEN, fg="white", font=self.font_bold, width=2)
        circ.pack(side="left")
        tt = tk.Frame(htl, bg=CARD)
        tt.pack(side="left", padx=8)
        tk.Label(tt, text="JSON Output", bg=CARD, fg=DARK, font=self.font_h2).pack(anchor="w")
        tk.Label(tt, text="Save the JSON file and upload it in the ORBAS converter.",
                 bg=CARD, fg=MUTED, font=self.font_small).pack(anchor="w")
        self.copy_btn = self._accent_button(top, "Copy JSON", DARK, self.on_copy)
        self.copy_btn.configure(state="disabled", bg="#cbd5e1")
        self.copy_btn.pack(side="right")
        # Saves the complete JSON (photos included) as a file for the converter.
        self.save_btn = self._accent_button(top, "Save JSON", GREEN, self.on_save)
        self.save_btn.configure(state="disabled", bg="#cbd5e1")
        self.save_btn.pack(side="right", padx=(0, 8))
        # Inline copy confirmation, sits just left of the Copy button.
        self.copy_ok = tk.Label(top, text="", bg=CARD, fg=OK_FG, font=self.font_bold)

        # Metadata panel (stat tiles) - populated after extraction.
        self.meta_card = tk.Frame(c, bg=BORDER)
        self.json_card_body = c

        self.json_text = scrolledtext.ScrolledText(
            c, bg=JSON_BG, fg=JSON_FG, insertbackground=JSON_FG,
            font=self.font_mono, wrap="none", relief="flat", bd=0,
            padx=10, pady=8,
        )
        self.json_text.pack(fill="both", expand=True, padx=14, pady=(6, 14))
        self.json_text.insert("1.0", "No extraction output yet.")
        self.json_text.configure(state="disabled")
        # Native copy / select-all shortcuts
        self.json_text.bind("<Control-a>", self._select_all_json)
        self.json_text.bind("<Control-A>", self._select_all_json)

    # ---- helpers -------------------------------------------------------
    def _set_status(self, widget, text, kind="muted"):
        colors = {"muted": MUTED, "ok": OK_FG, "err": ERR_FG}
        widget.configure(text=text, fg=colors.get(kind, MUTED))

    def _check_ready(self):
        ready = bool(self.pdf_path) and self.license_verified and not self.extracting
        if ready:
            self.extract_btn.configure(state="normal", bg=ORANGE)
        else:
            self.extract_btn.configure(state="disabled", bg="#cbd5e1")

    def _selected_jurisdiction(self):
        val = self.jur_var.get()
        if val.startswith("Auto"):
            return "auto"
        return val.split(" - ")[0]

    def _selected_doctype(self):
        name = self.doc_var.get()
        for code, label in REPORT_TYPES:
            if label == name:
                return code
        return "auto"

    # ---- drag and drop -------------------------------------------------
    def _setup_dnd(self):
        if not _DND_AVAILABLE:
            # No DnD library bundled - the drop zone still works as a Browse click.
            self.dz_main.configure(text="Choose a PDF from your computer")
            self.dz_hint.configure(text="click Browse to select a PDF or ZIP (up to 300 MB)")
            return
        try:
            self.dropzone.drop_target_register(DND_FILES)
            self.dropzone.dnd_bind("<<Drop>>", self._on_drop)
            self.dropzone.dnd_bind("<<DropEnter>>", self._on_drop_enter)
            self.dropzone.dnd_bind("<<DropLeave>>", self._on_drop_leave)
        except Exception:
            pass

    def _recolor_dropzone(self, bg):
        def walk(w):
            for child in w.winfo_children():
                if isinstance(child, tk.Frame) or isinstance(child, tk.Label):
                    try:
                        child.configure(bg=bg)
                    except tk.TclError:
                        pass
                walk(child)
        self.dropzone.configure(bg=bg)
        walk(self.dropzone)

    def _on_drop_enter(self, event):
        self.dropzone.configure(highlightbackground=BLUE, highlightcolor=BLUE)
        self._recolor_dropzone("#eff6ff")
        return event.action

    def _on_drop_leave(self, event):
        self.dropzone.configure(highlightbackground="#cbd5e1", highlightcolor="#cbd5e1")
        self._recolor_dropzone(self.dz_bg)
        return event.action

    def _on_drop(self, event):
        self._on_drop_leave(event)
        path = self._parse_dnd_path(event.data)
        if not path:
            return
        if not path.lower().endswith((".pdf", ".zip")) or not os.path.isfile(path):
            self.file_label.configure(text="Please drop a single PDF (or a zip with one PDF).", fg=ERR_FG)
            return
        self._set_pdf(path)

    @staticmethod
    def _parse_dnd_path(data):
        # tkdnd may return "{C:\path with spaces\a.pdf}" or several space-joined paths.
        if not data:
            return None
        data = data.strip()
        braced = re.findall(r"\{([^}]*)\}", data)
        if braced:
            return braced[0]
        return data.split()[0]

    # ---- zip input -----------------------------------------------------
    # A report can arrive zipped (agencies email them that way). The zip must
    # hold exactly one PDF; it is unpacked to a private temp folder that is
    # removed when the next file is chosen, on Refresh, or when the app closes.
    # Same limit as the web extractor: the file chosen (PDF or zip) and the PDF
    # inside a zip may each be at most 300 MB.
    MAX_FILE_MB = 300
    _ZIP_MAX_BYTES = MAX_FILE_MB * 1024 * 1024

    def _too_large(self, size_bytes, what="This file"):
        return "{} is {:.1f} MB. The maximum is {} MB.".format(
            what, size_bytes / (1024 * 1024), self.MAX_FILE_MB)

    def _cleanup_zip_dirs(self, keep=None):
        for d in list(getattr(self, "_zip_dirs", [])):
            if d != keep:
                shutil.rmtree(d, ignore_errors=True)
                self._zip_dirs.remove(d)

    def _unzip_report(self, zip_path):
        """(pdf_path, None) or (None, user-facing error)."""
        try:
            with zipfile.ZipFile(zip_path) as z:
                pdfs = [i for i in z.infolist() if not i.is_dir()
                        and i.filename.lower().endswith(".pdf")
                        and not i.filename.startswith("__MACOSX/")
                        and not os.path.basename(i.filename).startswith("._")]
                if not pdfs:
                    return None, "This zip has no PDF in it."
                if len(pdfs) > 1:
                    return None, ("This zip has {} PDFs in it. Please zip one report "
                                  "at a time.".format(len(pdfs)))
                info = pdfs[0]
                if info.file_size > self._ZIP_MAX_BYTES:
                    return None, self._too_large(info.file_size, "The PDF inside this zip")
                folder = tempfile.mkdtemp(prefix="orbas_zip_")
                self._zip_dirs = getattr(self, "_zip_dirs", []) + [folder]
                name = os.path.basename(info.filename.replace("\\", "/")) or "report.pdf"
                out = os.path.join(folder, name)
                written = 0
                with z.open(info) as src, open(out, "wb") as dst:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > self._ZIP_MAX_BYTES:
                            raise ValueError("too large")
                        dst.write(chunk)
                return out, None
        except (zipfile.BadZipFile, ValueError, RuntimeError, OSError, NotImplementedError):
            return None, ("This zip could not be opened (damaged, too large or "
                          "password-protected).")

    # ---- actions -------------------------------------------------------
    def _set_pdf(self, path):
        # Accept DIGITAL PDFs only. Before a file can be extracted we check, in
        # the background (off the UI thread so a large file never freezes the
        # window), that it has a real text layer. Scanned / image-only PDFs are
        # rejected here with a clear message, so a user never gets an empty
        # extraction from an unsupported file. Detection reads the text/image
        # layers - no OCR.
        self._pending_file = path
        self.pdf_path = None
        # Never pull the file out from under an extraction that is running.
        self._cleanup_zip_dirs(
            keep=os.path.dirname(self._extract_src) if self.extracting else None)
        self.file_label.configure(
            text=f"Checking file type:  {os.path.basename(path)} ...", fg=MUTED)
        self._check_ready()

        def worker():
            pdf = path
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            if size > self._ZIP_MAX_BYTES:
                self._queue.put(("file_check", path, "zip_error", self._too_large(size)))
                return
            if path.lower().endswith(".zip"):
                pdf, problem = self._unzip_report(path)
                if not pdf:
                    self._queue.put(("file_check", path, "zip_error", problem))
                    return
            try:
                fmt = classify_pdf_format(pdf)
            except Exception:
                fmt = "unknown"
            self._queue.put(("file_check", path, fmt, pdf))
        threading.Thread(target=worker, daemon=True).start()

    def on_browse(self):
        path = filedialog.askopenfilename(
            title="Select condition report PDF",
            filetypes=[("PDF or ZIP", "*.pdf *.zip"), ("PDF files", "*.pdf"),
                       ("ZIP files", "*.zip"), ("All files", "*.*")],
        )
        if not path or not os.path.isfile(path):
            return
        self._set_pdf(path)

    def _on_key_typed(self, event=None):
        if event and event.keysym in ("Return", "KP_Enter"):
            return
        self.license_verified = False
        self._check_ready()

    def _start_silent_revalidation(self):
        """On startup, silently re-validate a saved licence against the server.

        The licence is bound to this device and to one active subscription, so
        we check it live every launch. If it no longer validates (subscription
        inactive, device changed, key revoked) the stored activation is cleared
        and the user is asked to re-enter their key.
        """
        saved = load_activation()
        if not saved:
            return
        key = saved.get("license_key", "")
        email = saved.get("email", "")
        # Show the user what we're re-checking, but keep the UI usable.
        self.key_var.set(key)
        self.email_var.set(email)
        self.verify_btn.configure(state="disabled", text="Checking...")
        self._set_status(self.lic_label, "Checking your licence...", "muted")

        def worker():
            try:
                result = validate_license(key, email=email)
                ok = bool(result.get("valid"))
                if ok:
                    ltype = (result.get("license_type") or "").strip()
                    suffix = " ({})".format(ltype.title()) if ltype else ""
                    dev = device_usage_text(result)
                    dev_part = " {}.".format(dev) if dev else ""
                    msg = "Licence active{}.{} PDF extraction is enabled.".format(suffix, dev_part)
                else:
                    clear_activation()
                    msg = (result.get("error")
                           or "Your licence is no longer active. Please re-enter your product key.")
            except Exception as e:
                ok, msg = False, "Could not verify licence: {}".format(e)
            self._queue.put(("license", ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def on_verify(self):
        key = self.key_var.get().strip()
        email = self.email_var.get().strip()
        if not key:
            self._set_status(self.lic_label, "Please enter a product key.", "err")
            return

        # Demo/offline keys verify instantly - no network round trip.
        if key.upper() in DEMO_KEYS:
            self.license_verified = True
            self._set_status(self.lic_label,
                             "Product key verified. PDF extraction is now enabled.", "ok")
            self._check_ready()
            return

        self.verify_btn.configure(state="disabled", text="Verifying...")
        self._set_status(self.lic_label, "Checking product key...", "muted")

        def worker():
            try:
                result = validate_license(key, email=email)
                ok = bool(result.get("valid"))
                if ok:
                    # Remember this activation so we can silently re-check it on
                    # every future launch (device + subscription binding).
                    save_activation(key, email)
                    ltype = (result.get("license_type") or "").strip()
                    suffix = " ({})".format(ltype.title()) if ltype else ""
                    dev = device_usage_text(result)
                    dev_part = " {}.".format(dev) if dev else ""
                    msg = "Licence verified{}.{} PDF extraction is now enabled.".format(suffix, dev_part)
                else:
                    clear_activation()
                    msg = result.get("error") or "Invalid product key."
            except Exception as e:
                ok, msg = False, f"Verification error: {e}"
            self._queue.put(("license", ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def on_extract(self):
        if self.extracting or not self.pdf_path:
            return
        self.extracting = True
        self._check_ready()
        self.copy_btn.configure(state="disabled", bg="#cbd5e1")
        self.save_btn.configure(state="disabled", bg="#cbd5e1", text="Save JSON")
        self.copy_ok.pack_forget()
        self.meta_card.pack_forget()
        self._set_status(self.status_label, "Checking licence and subscription...", "muted")
        self.progress.pack(fill="x", padx=14, pady=(0, 4))
        self.progress.start(12)
        self._set_json("Extracting PDF data, please wait...")

        jur = self._selected_jurisdiction()
        doc = self._selected_doctype()
        embed_photos = self.embed_photos_var.get()
        enable_ocr = False  # digital-only app; scanned PDFs are rejected upstream
        path = self.pdf_path
        self._extract_src = path
        key = self.key_var.get().strip()
        email = self.email_var.get().strip()
        is_demo = key.upper() in DEMO_KEYS

        def worker():
            try:
                # Every extraction re-checks device, licence validity and
                # subscription plan status live before processing. Offline demo
                # keys skip the network round-trip.
                if not is_demo:
                    lic = validate_license(key, email=email)
                    if not lic.get("valid"):
                        self._queue.put(("extract_denied",
                                         lic.get("error") or "Licence check failed. Please re-verify your product key."))
                        return
                detected = detect_jurisdiction(path) if jur == "auto" else jur
                result = extract_pdf(
                    path, jurisdiction=detected,
                    report_type=doc, output_dir=None, save_images=False,
                    embed_images=embed_photos, enable_ocr=enable_ocr, app="desktop",
                )
                self._queue.put(("extract_ok", result))
            except Exception as e:
                self._queue.put(("extract_err", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def on_copy(self):
        if not self.extracted_json:
            return
        # Native Tk clipboard - instant, no subprocess.
        self.root.clipboard_clear()
        self.root.clipboard_append(self.extracted_json)
        self.root.update_idletasks()
        self._show_copied("Copied to clipboard!")

    def on_save(self):
        if not self.extracted_json or getattr(self, "_saving", False):
            return
        src = getattr(self, "_source_file", None) or getattr(self, "_extract_src", None) or "report"
        stem = os.path.splitext(os.path.basename(src))[0] or "report"
        start_dir = (getattr(self, "_save_dir", None)
                     or os.path.dirname(getattr(self, "_source_file", None) or "")
                     or os.path.expanduser("~"))
        target = filedialog.asksaveasfilename(
            title="Save JSON for the ORBAS converter", defaultextension=".json",
            filetypes=[("JSON file", "*.json")], initialdir=start_dir,
            initialfile=stem + ".json")
        if not target:
            return
        self._saving = True
        self.save_btn.configure(state="disabled", bg="#cbd5e1", text="Saving...")
        data = self.extracted_json

        def worker():
            # Write next to the target, then rename: a full disk or a crash never
            # leaves a half-written JSON behind under the real name.
            tmp = target + ".part"
            try:
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(data)
                os.replace(tmp, target)
                self._queue.put(("save_ok", target))
            except OSError as e:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                self._queue.put(("save_err", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _show_download_success(self):
        """'Download Successful' popup (product owner design, Dec 2026): next step = import in the JSON Converter."""
        if getattr(self, "_dl_popup", None) is not None and self._dl_popup.winfo_exists():
            self._dl_popup.lift()
            return
        GREEN_T, LIGHT, LBORDER, NAVY, TEXT, LINE = "#007653", "#EFF7F3", "#D5EAE0", "#10162D", "#334155", "#DCE3E8"
        ui = self.font_ui[0]
        top = tk.Toplevel(self.root)
        self._dl_popup = top
        top.title("Download Successful")
        top.configure(bg="#ffffff")
        top.resizable(False, False)
        top.transient(self.root)

        def close(_e=None):
            try:
                top.grab_release()
            except tk.TclError:
                pass
            top.destroy()
            self._dl_popup = None

        def proceed():
            close()
            webbrowser.open(JSON_CONVERTER_URL, new=2)

        head = tk.Frame(top, bg=LIGHT, highlightthickness=0)
        head.pack(fill="x")
        tk.Label(head, text="Download Successful", bg=LIGHT, fg=NAVY, font=(ui, 13, "bold"),
                 anchor="w").pack(side="left", padx=18, pady=12)
        tk.Button(head, text="\u2715", command=close, bg=LIGHT, fg="#64748B", activebackground="#DCECE4",
                  relief="flat", bd=0, font=(ui, 11), cursor="hand2").pack(side="right", padx=12)
        tk.Frame(top, bg=LBORDER, height=1).pack(fill="x")

        body = tk.Frame(top, bg="#ffffff")
        body.pack(fill="both", padx=22, pady=(20, 18))
        icon = tk.Canvas(body, width=62, height=62, bg="#ffffff", highlightthickness=0)
        icon.create_oval(2, 2, 60, 60, fill="#E5F3EC", outline="")
        icon.create_oval(16, 16, 46, 46, outline=GREEN_T, width=2)
        icon.create_line(23, 31, 29, 37, 40, 25, fill=GREEN_T, width=2, capstyle="round", joinstyle="round")
        icon.pack(pady=(0, 12))
        tk.Label(body, text="Your report data has been downloaded successfully.", bg="#ffffff", fg=TEXT,
                 font=(ui, 10)).pack(pady=(0, 16))
        step = tk.Frame(body, bg=LIGHT, highlightbackground=LBORDER, highlightthickness=1)
        step.pack(fill="x")
        tk.Label(step, text="\u2191  Next step: Import Report Data", bg=LIGHT, fg=GREEN_T, font=(ui, 10, "bold"),
                 anchor="w").pack(fill="x", padx=14, pady=(12, 4))
        tk.Label(step, text="Upload the downloaded file to the JSON Converter to import your report data into ORBAS.",
                 bg=LIGHT, fg=TEXT, font=(ui, 9), wraplength=400, justify="left", anchor="w").pack(fill="x", padx=14, pady=(0, 12))
        tk.Label(body, text="Would you like to proceed to the JSON Converter now?", bg="#ffffff", fg=TEXT,
                 font=(ui, 9)).pack(pady=(16, 0))

        tk.Frame(top, bg=LINE, height=1).pack(fill="x")
        foot = tk.Frame(top, bg="#ffffff")
        foot.pack(fill="x", padx=22, pady=14)
        no_wrap = tk.Frame(foot, bg="#CBD5E1")   # 1px light border, as in the design
        no_wrap.pack(side="left", expand=True, fill="x", padx=(0, 6))
        no_btn = tk.Button(no_wrap, text="No, Close", command=close, bg="#ffffff", fg=NAVY, activebackground="#F5F7F9",
                           relief="flat", bd=0, highlightthickness=0, font=(ui, 10, "bold"), cursor="hand2", padx=10, pady=8)
        no_btn.pack(fill="x", padx=1, pady=1)
        tk.Button(foot, text="Yes, Proceed  \u2192", command=proceed, bg=BRAND_GREEN, fg="#ffffff",
                  activebackground=BRAND_GREEN_DK, activeforeground="#ffffff", relief="flat", bd=0,
                  font=(ui, 10, "bold"), cursor="hand2", padx=10, pady=9).pack(side="left", expand=True, fill="x", padx=(6, 0))

        top.bind("<Escape>", close)
        top.protocol("WM_DELETE_WINDOW", close)
        top.update_idletasks()
        w, h = 480, top.winfo_reqheight()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 2)
        top.geometry("%dx%d+%d+%d" % (w, h, x, y))
        try:
            top.grab_set()
        except tk.TclError:
            pass
        no_btn.focus_set()

    def _reset_save_btn(self):
        if self.extracted_json and not self.extracting and not getattr(self, "_saving", False):
            self.save_btn.configure(state="normal", bg=GREEN, text="Save JSON")

    def _select_all_json(self, event=None):
        self.json_text.tag_add("sel", "1.0", "end-1c")
        self.json_text.mark_set("insert", "1.0")
        self.json_text.see("insert")
        return "break"

    def _show_copied(self, text):
        # The header has no room for an inline note next to two buttons, so the
        # confirmation goes in the status line and the button flashes green.
        self._set_status(self.status_label, "JSON " + text[0].lower() + text[1:], "ok")
        # Flash the Copy button green so the action is unmistakable.
        self.copy_btn.configure(text="✓ Copied", bg=BRAND_GREEN)
        if getattr(self, "_copy_reset_job", None):
            self.root.after_cancel(self._copy_reset_job)
        self._copy_reset_job = self.root.after(2500, self._reset_copy_ui)

    def _reset_copy_ui(self):
        self._copy_reset_job = None
        self.copy_ok.pack_forget()
        if self.extracted_json:
            self.copy_btn.configure(text="Copy JSON", bg=DARK)

    def on_refresh(self):
        """Clear the canvas and cached result - ready for a fresh upload."""
        if self.extracting:
            return
        self._cleanup_zip_dirs()
        self.pdf_path = None
        self.pdf_size_mb = None
        self._pending_file = None  # invalidate any in-flight file-type check
        self.extracted_json = ""
        # File selection
        self.file_label.configure(text="No file selected.", fg=MUTED)
        # Reset choices to Auto Detect
        try:
            self.jur_box.current(0)
            self.doc_box.current(0)
        except Exception:
            pass
        # JSON output + metadata
        self.meta_card.pack_forget()
        self._set_json("No extraction output yet.")
        self.copy_ok.pack_forget()
        self.copy_btn.configure(state="disabled", bg="#cbd5e1", text="Copy JSON")
        self.save_btn.configure(state="disabled", bg="#cbd5e1", text="Save JSON")
        # Progress / status
        try:
            self.progress.stop()
            self.progress.pack_forget()
        except Exception:
            pass
        self._set_status(self.status_label, "", "muted")
        self._check_ready()

    def _set_json(self, text):
        self.json_text.configure(state="normal")
        self.json_text.delete("1.0", "end")
        self.json_text.insert("1.0", text)
        self.json_text.configure(state="disabled")

    # ---- queue pump (thread -> UI) -------------------------------------
    def _poll_queue(self):
        try:
            while True:
                msg = self._queue.get_nowait()
                self._handle_message(msg)
        except queue.Empty:
            pass
        self.root.after(60, self._poll_queue)

    def _handle_message(self, msg):
        kind = msg[0]
        if kind == "file_check":
            _, path, fmt, pdf = msg
            # Ignore a stale result if the user has since picked another file
            # (and drop the folder a stale zip was unpacked into).
            if path != getattr(self, "_pending_file", None):
                stale_dir = os.path.dirname(pdf) if fmt != "zip_error" and pdf != path else None
                if stale_dir in getattr(self, "_zip_dirs", []):
                    shutil.rmtree(stale_dir, ignore_errors=True)
                    self._zip_dirs.remove(stale_dir)
                return
            if fmt == "digital":
                self.pdf_path = pdf
                self._source_file = path
                try:
                    self.pdf_size_mb = os.path.getsize(pdf) / (1024 * 1024)
                except OSError:
                    self.pdf_size_mb = 0.0
                via = f"\nfrom {os.path.basename(path)}" if pdf != path else ""
                self.file_label.configure(
                    text=f"Selected: {os.path.basename(pdf)}  "
                         f"({self.pdf_size_mb:.2f} MB){via}", fg=OK_FG)
            else:
                self.pdf_path = None
                self._cleanup_zip_dirs()
                if fmt == "zip_error":
                    reason = pdf
                elif fmt == "scanned":
                    reason = ("This looks like a scanned / image-only PDF. "
                              "This tool supports digital PDFs only - please "
                              "upload a digital (text-based) report.")
                elif fmt == "mixed":
                    reason = ("This PDF has scanned (image-only) pages. This "
                              "tool supports fully digital PDFs only - please "
                              "upload a digital (text-based) report.")
                elif fmt == "empty":
                    reason = "This PDF has no readable pages."
                else:
                    reason = "Could not read this PDF. Please try another file."
                self.file_label.configure(text=reason, fg=ERR_FG)
            self._check_ready()
            return
        if kind == "license":
            _, ok, text = msg
            self.license_verified = ok
            self.verify_btn.configure(state="normal", text="Verify")
            self._set_status(self.lic_label, text, "ok" if ok else "err")
            self._check_ready()
        elif kind == "extract_ok":
            result = msg[1]
            self.progress.stop()
            self.progress.pack_forget()
            self.extracting = False
            self.extracted_json = json.dumps(result, indent=2, ensure_ascii=False)
            self._set_json(self.extracted_json)
            self.copy_btn.configure(state="normal", bg=DARK, text="Copy JSON")
            if not getattr(self, "_saving", False):
                self.save_btn.configure(state="normal", bg=GREEN, text="Save JSON")
            self._set_status(self.status_label, "Extraction completed successfully.", "ok")
            self._show_summary(result)
            self._check_ready()
        elif kind in ("save_ok", "save_err"):
            self._saving = False
            ready = bool(self.extracted_json) and not self.extracting
            if kind == "save_ok":
                self._save_dir = os.path.dirname(msg[1])  # next save opens here
                try:
                    size = " (" + self._human_size(os.path.getsize(msg[1])) + ")"
                except OSError:
                    size = ""
                # The button confirms; the full path goes in the status line,
                # where a long file name has room.
                if ready:
                    self.save_btn.configure(state="normal", bg=BRAND_GREEN_DK, text="✓ Saved")
                    self.root.after(2500, self._reset_save_btn)
                self._set_status(self.status_label, "JSON saved" + size + ": " + msg[1], "ok")
                self._show_download_success()
            else:
                if ready:
                    self.save_btn.configure(state="normal", bg=GREEN, text="Save JSON")
                self._set_status(self.status_label, "Could not save the JSON: " + msg[1], "err")
        elif kind == "extract_err":
            self.progress.stop()
            self.progress.pack_forget()
            self.extracting = False
            self._set_json("Extraction failed.")
            self._set_status(self.status_label, f"Error: {msg[1]}", "err")
            self._check_ready()
        elif kind == "extract_denied":
            # Licence/subscription/device re-check failed at process time.
            self.progress.stop()
            self.progress.pack_forget()
            self.extracting = False
            self.license_verified = False
            clear_activation()
            self._set_json("Extraction blocked.")
            self._set_status(self.status_label, msg[1], "err")
            self._set_status(self.lic_label, msg[1], "err")
            self.verify_btn.configure(state="normal", text="Verify")
            self._check_ready()

    @staticmethod
    def _human_size(num_bytes):
        size = float(num_bytes)
        for unit in ("B", "KB", "MB"):
            if size < 1024 or unit == "MB":
                return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} MB"

    def _stat_tile(self, parent, row, col, label, value, pady, value_fg=DARK):
        cell = tk.Frame(parent, bg="white")
        cell.grid(row=row, column=col, sticky="nsew", padx=2, pady=pady)
        val = tk.Label(cell, text=str(value), bg="white", fg=value_fg,
                       font=(self.font_ui[0], STAT_FONT_MAX, "bold"), justify="center")
        val.pack()
        cap = tk.Label(cell, text=label.upper(), bg="white", fg="#94a3b8",
                       font=(self.font_ui[0], STAT_CAP_MAX, "bold"), justify="center")
        cap.pack(pady=(1, 0))
        # Both fonts are set later by _fit_stat_tiles, once the row knows its width.
        self._stat_values.append(val)
        self._stat_caps.append(cap)

    def _layout_stat_tiles(self):
        """(Re)build the tile grid at self._stat_cols tiles per row."""
        tiles = self._stat_tiles
        for ch in tiles.grid_slaves():
            ch.destroy()
        self._stat_values = []
        self._stat_caps = []
        cols = self._stat_cols
        rows = -(-len(self._stat_specs) // cols)

        # Tiles sit on even columns, the hairline dividers on the odd ones. Columns
        # left over from a wider layout are reset, or grid keeps weighting them.
        for c in range(STAT_COLS_MAX * 2):
            tile_col = c % 2 == 0 and c < cols * 2
            tiles.columnconfigure(c, weight=1 if tile_col else 0,
                                  uniform="tile" if tile_col else "")

        for i, (label, value) in enumerate(self._stat_specs):
            row, c = divmod(i, cols)
            pady = (0, 8) if rows > 1 and row == 0 else 0
            self._stat_tile(tiles, row, c * 2, label, value, pady)
            if c < cols - 1:
                tk.Frame(tiles, bg="#eef2f7", width=1).grid(
                    row=row, column=c * 2 + 1, sticky="ns", pady=2)

    def _stat_avail(self, cols, margin=0):
        """Width one tile's text may occupy if the row were split into `cols`.

        Derived from the row width imposed by the card - not from the cells, whose
        widths grow with their own content and so would happily report "it fits"
        while the row overflows the card.
        """
        room = self._stat_tiles.winfo_width() - (cols - 1)   # 1px divider between tiles
        return int(room / cols) - 4 - 6 - margin             # cell padx, label border/pad

    def _best_stat_size(self, avail):
        """Largest (value, caption) font pair that fits `avail`, or None if none does."""
        def fits(size, labels):
            f = tkfont.Font(family=self.font_ui[0], size=size, weight="bold")
            return all(f.measure(lbl.cget("text")) <= avail for lbl in labels)

        for size in range(STAT_FONT_MAX, STAT_FONT_MIN - 1, -1):
            # Captions ride 4pt below the values, the ratio the card was designed at;
            # they get their own floor so they stay legible.
            cap = max(STAT_CAP_MIN, min(STAT_CAP_MAX, size - 4))
            if fits(size, self._stat_values) and fits(cap, self._stat_caps):
                return size, cap
        return None

    def _fit_stat_tiles(self):
        """Size - and if need be reflow - the stat tiles to the room the card has.

        The tiles split the card width equally, so the space each one gets is decided
        by the window size and the user's display scaling, not by the text. A value
        like "Combined" is a single word with nowhere to break, so a fixed wrap limit
        just splits it mid-word ("combine" / "d"); scaling the text to the measured
        width is what keeps it on one line. Once even the smallest font stops fitting
        the row folds into two rows of four rather than shrinking into illegibility.
        """
        if not self._stat_values or self._stat_busy:
            return
        avail = self._stat_avail(self._stat_cols)
        if avail < 24:
            return  # Not laid out yet; the next <Configure> will have real numbers.

        best = self._best_stat_size(avail)
        if best is None and self._stat_cols == STAT_COLS_MAX:
            self._relayout_stat_tiles(STAT_COLS_MIN)
            return
        if self._stat_cols == STAT_COLS_MIN:
            # Back to one row only once it fits with room to spare, so that dragging
            # the window across the threshold cannot flip the layout back and forth.
            if self._best_stat_size(self._stat_avail(STAT_COLS_MAX, margin=12)):
                self._relayout_stat_tiles(STAT_COLS_MAX)
                return

        size, cap_size = best or (STAT_FONT_MIN, STAT_CAP_MIN)
        if (size, avail) == self._stat_fit:
            return  # Avoid re-entering <Configure> for a fit we already applied.
        self._stat_fit = (size, avail)

        for lbl in self._stat_values:
            # Wrapping is only ever allowed at a space. Left to itself Tk breaks a
            # too-long single word mid-word - which is the "combine / d" the tiles
            # used to show.
            lbl.configure(font=(self.font_ui[0], size, "bold"),
                          wraplength=avail if " " in lbl.cget("text") else 0)
        for lbl in self._stat_caps:
            lbl.configure(font=(self.font_ui[0], cap_size, "bold"),
                          wraplength=avail if " " in lbl.cget("text") else 0)

    def _relayout_stat_tiles(self, cols):
        """Rebuild at a different tile count, without re-entering via <Configure>."""
        self._stat_cols = cols
        self._stat_fit = None
        self._stat_busy = True
        try:
            self._layout_stat_tiles()
        finally:
            self._stat_busy = False
        self.root.after_idle(self._fit_stat_tiles)

    def _show_summary(self, result):
        for ch in self.meta_card.winfo_children():
            ch.destroy()
        self._stat_values = []
        self._stat_caps = []
        self._stat_fit = None

        areas = result.get("areas", [])
        comps = sum(len(a.get("components", [])) for a in areas)
        meta = result.get("report_metadata", {})
        # The validation result is worked out by the engine (same on the web).
        check = result.get("extraction") or {}
        missing = list(check.get("validation_missing") or [])
        passed = check.get("validation_status", "passed" if not missing else "review") == "passed"

        fname = meta.get("source_file") or (
            os.path.basename(self.pdf_path) if self.pdf_path else "N/A")
        pdf_size = f"{self.pdf_size_mb:.2f} MB" if self.pdf_size_mb is not None else "N/A"
        json_size = self._human_size(len(self.extracted_json.encode("utf-8")))

        inner = tk.Frame(self.meta_card, bg="white")
        inner.pack(fill="x", padx=1, pady=1)

        # Header: source file (left) + validation badge (right)
        hdr = tk.Frame(inner, bg="white")
        hdr.pack(fill="x", padx=14, pady=(11, 8))
        fl = tk.Frame(hdr, bg="white")
        fl.pack(side="left", fill="x", expand=True)
        tk.Label(fl, text="SOURCE FILE", bg="white", fg="#94a3b8",
                 font=(self.font_ui[0], 8, "bold")).pack(anchor="w")
        tk.Label(fl, text=fname, bg="white", fg=DARK, font=self.font_bold,
                 anchor="w").pack(anchor="w")
        # Which inspection app made the report. Unrecognised is said out loud:
        # a layout we have never seen is the likeliest to need a second look.
        software = meta.get("source_software")
        tk.Label(fl, text=("Software: " + software) if software
                 else "Software: not recognised - please check the result",
                 bg="white", fg=(MUTED if software else "#b45309"),
                 font=self.font_small, anchor="w").pack(anchor="w", pady=(2, 0))
        badge_bg = "#dcfce7" if passed else "#fef3c7"
        badge_fg = "#15803d" if passed else "#b45309"
        tk.Label(hdr, text=("VALIDATION  PASSED" if passed else "VALIDATION  REVIEW"),
                 bg=badge_bg, fg=badge_fg, font=(self.font_ui[0], 9, "bold"),
                 padx=12, pady=6).pack(side="right", anchor="n")

        tk.Frame(inner, bg="#eef2f7", height=1).pack(fill="x", padx=14)

        # Stat tiles
        tiles = tk.Frame(inner, bg="white")
        tiles.pack(fill="x", padx=12, pady=(10, 12))
        stats = [
            ("Jurisdiction", result.get("jurisdiction", "N/A")),
            # "move_in" / "combined" -> "Move In" / "Combined" for display only;
            # the JSON value itself is untouched.
            ("Doc Type", str(result.get("document_type") or "N/A").replace("_", " ").title()),
            ("Format", (meta.get("file_format") or "N/A").title()),
            ("Pages", meta.get("total_pages", 0)),
            ("Areas", len(areas)),
            ("Records", comps),
            ("PDF Size", pdf_size),
            ("JSON Size", json_size),
        ]
        self._stat_specs = stats
        self._stat_tiles = tiles
        self._stat_cols = STAT_COLS_MAX
        self._layout_stat_tiles()

        # Re-fit whenever the row is (re)sized - first layout, window resize, maximise.
        tiles.bind("<Configure>", lambda e: self._fit_stat_tiles())
        self.root.after_idle(self._fit_stat_tiles)

        if missing:
            tk.Label(inner, text="Not found in this PDF: " + ", ".join(missing),
                     bg="white", fg="#b45309", font=self.font_small, anchor="w").pack(
                     fill="x", padx=14, pady=(0, 10))

        self.meta_card.pack(fill="x", padx=14, pady=(2, 8), before=self.json_text)


def run_gui():
    _enable_dpi_awareness()
    # TkinterDnD.Tk() is a drop-in Tk root that also enables file drag-and-drop.
    if _DND_AVAILABLE:
        try:
            root = TkinterDnD.Tk()
        except Exception:
            root = tk.Tk()
    else:
        root = tk.Tk()
    app = OrbasApp(root)
    try:
        root.mainloop()
    finally:
        app._cleanup_zip_dirs()   # unpacked zip reports never outlive the app
