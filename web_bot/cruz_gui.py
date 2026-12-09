import os
import re
import sys
import threading
import webbrowser
import signal
import subprocess
import tkinter as tk
from tkinter import messagebox
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent

SHEET_URL = "https://docs.google.com/spreadsheets/d/1gKwYcCMU539vxjbVOf3Lo4SCOdPKgtiT6UgoNdwwJbk"
BOT_SCRIPT = project_root / "web_bot" / "zoom_standalone_bot.py"

# Palette
BG_OBSIDIAN = "#090D14"
SURFACE_GLASS = "#111724"
SURFACE_HEADER = "#0E131E"
BORDER_GLASS = "#1E293B"
BORDER_FOCUS = "#FF6B00"
ACCENT = "#FF6B00"
ACCENT_HOVER = "#E05D00"
ACCENT_BADGE_BG = "#1E1914"
TEXT_WHITE = "#F8FAFC"
TEXT_MUTED = "#94A3B8"
TEXT_DARK = "#64748B"
TEXT_LOG = "#CBD5E1"
TERMINAL_BG = "#06090F"
INPUT_BG = "#0B0E17"
GREEN = "#10B981"
RED = "#EF4444"
GREY = "#64748B"

FONT_UI = "Segoe UI"
FONT_MONO = "Consolas"

# Lines from the bot look like: [Speaker Name - HH:MM:SS]: text
TRANSCRIPT_LINE = re.compile(r"\[(?P<speaker>[^\[\]]+?) - (?P<time>\d{2}:\d{2}:\d{2})\]:\s*(?P<text>.*)")


class GlassEntry(tk.Frame):
    """Input field inside a frosted border. The border glows orange when the field has focus."""

    def __init__(self, parent, default_text="", show=None, **kwargs):
        super().__init__(parent, bg=BORDER_GLASS, padx=1, pady=1, **kwargs)
        self.entry = tk.Entry(
            self,
            font=(FONT_UI, 11),
            bg=INPUT_BG,
            fg=TEXT_WHITE,
            insertbackground=ACCENT,
            relief="flat",
            show=show,
        )
        self.entry.pack(fill="both", expand=True, padx=8, pady=7)
        if default_text:
            self.entry.insert(0, default_text)
        self.entry.bind("<FocusIn>", lambda e: self.config(bg=BORDER_FOCUS))
        self.entry.bind("<FocusOut>", lambda e: self.config(bg=BORDER_GLASS))

    def get(self):
        return self.entry.get()


class HoverButton(tk.Button):
    """A flat button that changes colour on hover, so the glass controls feel responsive."""

    def __init__(self, parent, base_bg, hover_bg, **kwargs):
        super().__init__(parent, bg=base_bg, relief="flat", cursor="hand2", **kwargs)
        self.base_bg = base_bg
        self.hover_bg = hover_bg
        self.bind("<Enter>", lambda e: self._paint(self.hover_bg))
        self.bind("<Leave>", lambda e: self._paint(self.base_bg))

    def _paint(self, colour):
        if self["state"] != "disabled":
            self.config(bg=colour)


class CruzScribeApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Cruz Scribe")
        self.root.geometry("680x800")
        self.root.minsize(600, 700)
        self.root.configure(bg=BG_OBSIDIAN)

        self.bot_process = None
        self.is_running = False

        self._build_header()
        self._build_body()
        self._log("Ready. Enter the meeting details to connect.", "system")

    # ---- layout ----

    def _build_header(self):
        header = tk.Frame(self.root, bg=SURFACE_HEADER, padx=28, pady=18)
        header.pack(fill="x")

        row = tk.Frame(header, bg=SURFACE_HEADER)
        row.pack(fill="x")

        tk.Label(row, text="CRUZ SCRIBE", font=(FONT_UI, 16, "bold"),
                 fg=TEXT_WHITE, bg=SURFACE_HEADER).pack(side="left")

        badge = tk.Label(row, text="INTELLIGENCE ENGINE", font=(FONT_UI, 8, "bold"),
                         fg=ACCENT, bg=ACCENT_BADGE_BG, padx=8, pady=2,
                         highlightthickness=1, highlightbackground="#4A2A10")
        badge.pack(side="left", padx=(12, 0))

        # Thin orange divider between the header and the content.
        tk.Frame(self.root, bg=ACCENT, height=2).pack(fill="x")

    def _build_body(self):
        content = tk.Frame(self.root, bg=BG_OBSIDIAN, padx=24, pady=18)
        content.pack(fill="both", expand=True)

        # Meeting parameters card.
        panel = tk.Frame(content, bg=SURFACE_GLASS, highlightthickness=1,
                         highlightbackground=BORDER_GLASS, padx=18, pady=16)
        panel.pack(fill="x")

        tk.Label(panel, text="MEETING PARAMETERS", font=(FONT_UI, 9, "bold"),
                 fg=TEXT_DARK, bg=SURFACE_GLASS).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

        tk.Label(panel, text="Meeting ID", font=(FONT_UI, 9, "bold"),
                 fg=TEXT_MUTED, bg=SURFACE_GLASS).grid(row=1, column=0, sticky="w", pady=(2, 4))
        self.input_id = GlassEntry(panel)
        self.input_id.grid(row=2, column=0, sticky="ew", padx=(0, 8), pady=(0, 10))

        tk.Label(panel, text="Passcode", font=(FONT_UI, 9, "bold"),
                 fg=TEXT_MUTED, bg=SURFACE_GLASS).grid(row=1, column=1, sticky="w", pady=(2, 4))
        self.input_pwd = GlassEntry(panel, show="*")
        self.input_pwd.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=(0, 10))

        tk.Label(panel, text="Participant Display Name", font=(FONT_UI, 9, "bold"),
                 fg=TEXT_MUTED, bg=SURFACE_GLASS).grid(row=3, column=0, columnspan=2, sticky="w", pady=(2, 4))
        self.input_name = GlassEntry(panel, default_text="Cruz Scribe")
        self.input_name.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 8))

        self.var_local_audio = tk.BooleanVar(value=False)
        self.chk_local_audio = tk.Checkbutton(
            panel,
            text="Also play bot voice on local speakers (for testing / muted Zoom)",
            variable=self.var_local_audio,
            font=(FONT_UI, 8),
            fg=TEXT_MUTED, bg=SURFACE_GLASS,
            selectcolor=INPUT_BG, activebackground=SURFACE_GLASS, activeforeground=TEXT_WHITE,
            relief="flat", highlightthickness=0
        )
        self.chk_local_audio.grid(row=5, column=0, columnspan=2, sticky="w")

        panel.columnconfigure(0, weight=1)
        panel.columnconfigure(1, weight=1)

        # Action controls.
        actions = tk.Frame(content, bg=BG_OBSIDIAN)
        actions.pack(fill="x", pady=(16, 6))

        self.btn_join = HoverButton(actions, ACCENT, ACCENT_HOVER, text="CONNECT & JOIN",
                                    font=(FONT_UI, 10, "bold"), fg=TEXT_WHITE,
                                    activebackground=ACCENT_HOVER, activeforeground=TEXT_WHITE,
                                    pady=11, command=self.start_meeting)
        self.btn_join.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_leave = HoverButton(actions, SURFACE_GLASS, "#241B1F", text="DISCONNECT",
                                     font=(FONT_UI, 10, "bold"), fg=RED,
                                     activebackground="#241B1F", activeforeground=RED,
                                     highlightthickness=1, highlightbackground="#3F2228",
                                     pady=11, state="disabled", command=self.leave_meeting)
        self.btn_leave.pack(side="right", fill="x", expand=True, padx=(6, 0))

        # Status strip and sheet link.
        status = tk.Frame(content, bg=SURFACE_GLASS, highlightthickness=1,
                          highlightbackground=BORDER_GLASS, padx=14, pady=9)
        status.pack(fill="x", pady=(10, 4))

        self.status_canvas = tk.Canvas(status, width=10, height=10, bg=SURFACE_GLASS, highlightthickness=0)
        self.status_canvas.pack(side="left", padx=(0, 8))
        self.status_dot = self.status_canvas.create_oval(1, 1, 9, 9, fill=GREEN, outline="")

        self.lbl_status = tk.Label(status, text="SYSTEM READY", font=(FONT_UI, 9, "bold"),
                                   fg=GREEN, bg=SURFACE_GLASS)
        self.lbl_status.pack(side="left")

        HoverButton(status, SURFACE_HEADER, "#1C273C", text="OPEN GOOGLE SHEET",
                    font=(FONT_UI, 8, "bold"), fg=ACCENT, activebackground="#1C273C",
                    activeforeground=ACCENT, highlightthickness=1, highlightbackground=BORDER_GLASS,
                    padx=10, pady=3, command=lambda: webbrowser.open(SHEET_URL)).pack(side="right")

        # Live transcript.
        tk.Label(content, text="LIVE TRANSCRIPT STREAM", font=(FONT_UI, 8, "bold"),
                 fg=TEXT_DARK, bg=BG_OBSIDIAN).pack(anchor="w", pady=(10, 4))

        term_frame = tk.Frame(content, bg=BORDER_GLASS, padx=1, pady=1)
        term_frame.pack(fill="both", expand=True)

        self.txt_log = tk.Text(term_frame, bg=TERMINAL_BG, fg=TEXT_LOG, font=(FONT_MONO, 10),
                               relief="flat", wrap="word", padx=12, pady=10,
                               insertbackground=ACCENT, highlightthickness=0)
        self.txt_log.pack(fill="both", expand=True)
        self.txt_log.config(state="disabled")

        self.txt_log.tag_config("timestamp", foreground=ACCENT)
        self.txt_log.tag_config("speaker", foreground=TEXT_WHITE, font=(FONT_MONO, 10, "bold"))
        self.txt_log.tag_config("text", foreground=TEXT_LOG)
        self.txt_log.tag_config("system", foreground=TEXT_MUTED)
        self.txt_log.tag_config("error", foreground=RED)

    # ---- helpers ----

    def _log(self, message, tag="system"):
        self.txt_log.config(state="normal")
        self.txt_log.insert(tk.END, message + "\n", tag)
        self.txt_log.see(tk.END)
        self.txt_log.config(state="disabled")

    def _log_transcript(self, speaker, timestamp, text):
        self.txt_log.config(state="normal")
        self.txt_log.insert(tk.END, f"[{speaker} - ", "system")
        self.txt_log.insert(tk.END, timestamp, "timestamp")
        self.txt_log.insert(tk.END, "] ", "system")
        self.txt_log.insert(tk.END, speaker, "speaker")
        self.txt_log.insert(tk.END, f": {text}\n", "text")
        self.txt_log.see(tk.END)
        self.txt_log.config(state="disabled")

    def set_status(self, text, colour):
        self.lbl_status.config(text=text, fg=colour)
        self.status_canvas.itemconfig(self.status_dot, fill=colour)

    # ---- actions ----

    def start_meeting(self):
        meeting_id = self.input_id.get().strip().replace(" ", "")
        passcode = self.input_pwd.get().strip()
        name = self.input_name.get().strip() or "Cruz Scribe"

        if not meeting_id.isdigit():
            messagebox.showerror("Meeting ID", "Enter the meeting ID as digits only.")
            return
        if not BOT_SCRIPT.exists():
            messagebox.showerror("Missing file", f"Cannot find {BOT_SCRIPT.name} in the web_bot folder.")
            return

        self.btn_join.config(state="disabled", bg="#334155")
        self.btn_leave.config(state="normal", bg=SURFACE_GLASS)
        self.set_status("INITIALIZING CONNECTION", ACCENT)
        self._log(f"Connecting to meeting {meeting_id} as {name}.", "system")
        self.is_running = True

        local_audio = bool(self.var_local_audio.get())
        threading.Thread(target=self._run_bot, args=(meeting_id, passcode, name, local_audio), daemon=True).start()

    def _run_bot(self, meeting_id, passcode, bot_name="Cruz Scribe", local_audio=False):
        command = [sys.executable, "-u", str(BOT_SCRIPT), "--meeting", meeting_id, "--passcode", passcode, "--bot-name", bot_name]
        if local_audio:
            command.append("--local-audio")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", FOR_DISABLE_CONSOLE_CTRL_HANDLER="1")
        try:
            self.bot_process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                text=True, bufsize=1, encoding="utf-8", errors="replace", env=env)
        except OSError as error:
            self.root.after(0, self._log, f"Could not start the bot: {error}", "error")
            self.root.after(0, self._on_bot_exit)
            return

        for line in self.bot_process.stdout:
            line = line.strip()
            if not line:
                continue
            self.root.after(0, self._handle_line, line)

        self.root.after(0, self._on_bot_exit)

    def _handle_line(self, line):
        match = TRANSCRIPT_LINE.search(line)
        if match:
            self._log_transcript(match.group("speaker"), match.group("time"), match.group("text"))
            return

        lowered = line.lower()
        if "microphone unmuted" in lowered or "actively monitoring" in lowered or "successfully entered" in lowered:
            self.set_status("LIVE IN SESSION | RECORDING", GREEN)
        elif "waiting room" in lowered or "waiting for host" in lowered or "waiting for the host" in lowered:
            self.set_status("IN WAITING ROOM | AWAITING ADMISSION", ACCENT)
        elif "connecting to zoom" in lowered:
            self.set_status("CONNECTING TO ZOOM SESSION", ACCENT)

        tag = "error" if "error" in lowered or "failed" in lowered else "system"
        self._log(line, tag)

    def _on_bot_exit(self):
        self.is_running = False
        self.bot_process = None
        self._leaving = False
        self.btn_join.config(state="normal", bg=ACCENT)
        self.btn_leave.config(state="disabled", bg=SURFACE_GLASS)
        self.set_status("DISCONNECTED", GREY)
        self._log("Session ended. Transcript records are updated in the Google Sheet.", "system")

    def leave_meeting(self):
        proc = self.bot_process
        if proc and proc.poll() is None:
            # Ignore repeat presses while the bot is shutting down.
            if getattr(self, "_leaving", False):
                return
            self._leaving = True
            self.btn_leave.config(state="disabled")
            self.set_status("DISCONNECTING | SYNCING", ACCENT)
            self._log("Disconnecting and flushing final meeting records to Google Sheet...", "system")
            def _graceful_stop():
                try:
                    if proc.stdin:
                        proc.stdin.write("QUIT\n")
                        proc.stdin.flush()
                        proc.stdin.close()
                    proc.wait(timeout=35.0)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            threading.Thread(target=_graceful_stop, daemon=True).start()
        else:
            self._on_bot_exit()


if __name__ == "__main__":
    root = tk.Tk()
    CruzScribeApp(root)
    root.mainloop()