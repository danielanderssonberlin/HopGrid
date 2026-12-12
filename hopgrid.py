#!/usr/bin/env python3
"""
HopGrid – eine App für beide Rollen.

Beim Start wählt man:
    - "Diesen Rechner freigeben"        -> Host (Bildschirm teilen, steuern lassen)
    - "Mit anderem Rechner verbinden"   -> Client (fremden Bildschirm sehen und steuern)

Start:
    python hopgrid.py                 # Auswahlfenster
    python hopgrid.py --mode host     # direkt freigeben
    python hopgrid.py --mode client --host Büro-PC
    python hopgrid.py --autostart     # wie --mode host, startet sofort mit gespeicherter Freigabe
"""

import argparse
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser

import customtkinter as ctk

import autostart
import protocol as proto
import ui
import updater
from version import VERSION
from dpi import enable_dpi_awareness


def parse_args():
    parser = argparse.ArgumentParser(description="HopGrid – Fernzugriff im lokalen Netz")
    parser.add_argument("--mode", choices=["host", "client"], help="Auswahl überspringen")
    parser.add_argument(autostart.AUTOSTART_ARG, dest="autostart", action="store_true",
                        help="Freigabe sofort mit gespeicherten Daten starten")
    # Gemeinsam
    parser.add_argument("--port", type=int, help=f"Port (Standard {proto.DEFAULT_PORT})")
    parser.add_argument("--user", help="Benutzername (vorausgefüllt)")
    # Client
    parser.add_argument("--host", help="Client: Alias oder IP des Hosts")
    parser.add_argument("--cmd-as-ctrl", action="store_true",
                        help="Client: Cmd/Windows-Taste als Strg senden (Mac steuert Windows)")
    # Host
    parser.add_argument("--alias", help="Host: Name im LAN (Standard: Rechnername)")
    parser.add_argument("--bind", default="0.0.0.0", help="Host: Adresse zum Lauschen")
    parser.add_argument("--fps", type=int, default=15, help="Host: Bilder pro Sekunde (1-60)")
    parser.add_argument("--quality", type=int, default=85, help="Host: JPEG-Qualität (10-95)")
    parser.add_argument("--max-width", type=int, default=2560, help="Host: maximale Bildbreite")
    parser.add_argument("--monitor", type=int, default=1, help="Host: Monitor-Nummer")
    parser.add_argument("--allow-public", action="store_true",
                        help="Host: auch nicht-private IPs erlauben (nicht empfohlen)")
    # parse_known_args: macOS kann beim App-Start eigene Argumente (-psn_…) anhängen
    args, _unknown = parser.parse_known_args()
    if args.autostart:
        args.mode = "host"
    return args


class App:
    """Hält das Hauptfenster und wechselt zwischen Start, Freigabe und Verbinden."""

    def __init__(self, root, args):
        self.root = root
        self.args = args
        self.screen = None
        root.title("HopGrid")
        root.configure(fg_color=ui.BG)
        ui.set_window_icon(root)
        if args.mode == "host":
            self.open_host(with_back=False)
        elif args.mode == "client":
            self.open_client(with_back=False)
        else:
            self.open_start()
        updater.cleanup_old()
        self.update_dismissed = None   # Version, bei der "Später" gewählt wurde
        self.update_dialog = None
        self.root.after(4000, self.check_updates)

    # ----------------------------- Updates -----------------------------
    def check_updates(self):
        """Fragt GitHub im Hintergrund nach einem neuen Release, danach alle 6 Stunden."""
        result = queue.Queue()
        threading.Thread(target=lambda: result.put(updater.check()), daemon=True).start()
        self._wait_for(result, self._offer_update)
        self.root.after(updater.CHECK_INTERVAL_MS, self.check_updates)

    def _wait_for(self, result, then):
        try:
            value = result.get_nowait()
        except queue.Empty:
            self.root.after(300, lambda: self._wait_for(result, then))
            return
        then(value)

    def _busy(self):
        """Läuft gerade eine Verbindung? Dann nicht stören und nicht neu starten."""
        if getattr(self.screen, "session_ui", False):
            return True
        host = sys.modules.get("host")
        if host is not None:
            with host._active_lock:
                return bool(host._active_conns)
        return False

    def _offer_update(self, update):
        if update is None or self.update_dialog is not None:
            return
        if self._busy():
            self.root.after(10 * 60 * 1000, lambda: self._offer_update(update))
            return
        hidden = self.root.state() == "withdrawn"
        if hidden and update.can_install:
            # Freigabe läuft unsichtbar im Hintergrund: still aktualisieren und weitermachen
            self.update_dialog = UpdateDialog(
                self.root, update, self._restart_into, silent=True,
                on_close=lambda: setattr(self, "update_dialog", None))
            return
        if update.version == self.update_dismissed:
            return
        self.update_dialog = UpdateDialog(self.root, update, self._restart_into,
                                          on_close=lambda: self._dialog_closed(update))

    def _dialog_closed(self, update):
        self.update_dialog = None
        self.update_dismissed = update.version

    def _restart_into(self, path):
        """Neue Version starten und diese beenden (Freigabe sauber stoppen, Port frei)."""
        screen = self.screen
        try:
            if getattr(screen, "server", None) is not None:
                screen.stop()
            if getattr(screen, "tray", None) is not None:
                screen.tray.stop()
        except Exception:
            pass
        updater.restart(path)
        os._exit(0)

    def _clear(self):
        if self.screen is not None and hasattr(self.screen, "destroy"):
            self.screen.destroy()
        self.screen = None
        for child in self.root.winfo_children():
            child.destroy()
        self.root.unbind("<Return>")
        self.root.protocol("WM_DELETE_WINDOW", self.root.destroy)
        if sys.platform == "darwin":
            self.root.createcommand("::tk::mac::Quit", self.root.destroy)

    def open_start(self):
        self._clear()
        self.root.title("HopGrid")
        self.root.minsize(480, 300)
        self.root.after(10, lambda: self.root.tk.call("wm", "geometry", self.root._w, ""))
        self.screen = StartScreen(self.root, self.open_host, self.open_client)

    def open_host(self, with_back=True):
        import host  # lädt OpenCV/mss/pynput erst, wenn sie gebraucht werden
        self._clear()
        self.root.minsize(540, 300)  # Höhe passt sich dem Inhalt an
        self.screen = host.HostWindow(self.root, self.args, autostart_launch=self.args.autostart,
                                      on_back=self.open_start if with_back else None)

    def open_client(self, with_back=True):
        import client
        self._clear()
        self.root.minsize(500, 300)  # Höhe passt sich dem Inhalt an
        self.screen = client.ClientApp(self.root, self.args,
                                       on_back=self.open_start if with_back else None)


class UpdateDialog:
    """Fragt nach dem Update, lädt es mit Fortschritt und startet neu.
    silent=True: ohne Fenster installieren (Freigabe im Hintergrund)."""

    def __init__(self, root, update, on_installed, on_close=None, silent=False):
        self.root = root
        self.update = update
        self.on_installed = on_installed
        self.on_close = on_close
        self.events = queue.Queue()
        self.top = None
        if silent:
            self._start_install()
            return
        self.top = top = ctk.CTkToplevel(root)
        top.title("HopGrid – Update")
        top.configure(fg_color=ui.BG)
        top.resizable(False, False)
        top.transient(root)
        box = ctk.CTkFrame(top, fg_color="transparent")
        box.pack(padx=ui.S4, pady=ui.S4)
        ui.label(box, f"HopGrid {update.version} ist da", "h2").pack(anchor="w")
        ui.label(box, f"Installiert ist Version {VERSION}.", "body", ui.MUTED
                 ).pack(anchor="w", pady=(ui.S1, ui.S3))
        self.status = ui.label(box, "", "small", ui.MUTED, justify="left", wraplength=360)
        self.progress = ctk.CTkProgressBar(box, height=6, corner_radius=3,
                                           progress_color=ui.PRIMARY)
        self.progress.set(0)
        if update.can_install:
            self.main_btn = ui.primary_button(box, "Jetzt aktualisieren", self._start_install)
        else:
            self.main_btn = ui.primary_button(box, "Download-Seite öffnen", self._open_page)
            self.status.configure(text="Automatisch aktualisieren geht nur in der installierten "
                                       "App. Die neue Version gibt es auf GitHub.")
            self.status.pack(anchor="w", pady=(0, ui.S2))
        self.main_btn.pack(fill="x")
        self.later_btn = ui.secondary_button(box, "Später", self.close)
        self.later_btn.pack(fill="x", pady=(ui.S2, 0))
        self.box = box
        top.protocol("WM_DELETE_WINDOW", self.close)
        top.bind("<Escape>", lambda _e: self.close())
        top.after(50, top.lift)

    def _open_page(self):
        webbrowser.open(updater.RELEASES_PAGE)
        self.close()

    def close(self):
        if self.top is not None:
            try:
                self.top.destroy()
            except tk.TclError:
                pass
        if self.on_close:
            self.on_close()

    def _start_install(self):
        if self.top is not None:
            self.main_btn.configure(state="disabled", text="Lade herunter …")
            self.later_btn.configure(state="disabled")
            self.progress.pack(fill="x", pady=(ui.S3, 0), before=self.main_btn)
            self.status.pack(anchor="w", pady=(ui.S1, ui.S2), before=self.main_btn)

        def work():
            try:
                path = updater.install(self.update,
                                       lambda f: self.events.put(("progress", f)))
                self.events.put(("done", path))
            except Exception as exc:
                self.events.put(("error", str(exc)))
        threading.Thread(target=work, daemon=True).start()
        self._poll()

    def _poll(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "progress" and self.top is not None:
                self.progress.set(value)
                self.status.configure(text=f"{int(value * 100)} %")
            elif kind == "done":
                if self.top is not None:
                    self.status.configure(text="Fertig – HopGrid startet neu …")
                self.root.after(400, lambda: self.on_installed(value))
                return
            elif kind == "error":
                if self.top is None:
                    print(f"[!] Update fehlgeschlagen: {value}", file=sys.stderr)
                    if self.on_close:
                        self.on_close()
                    return
                self.progress.pack_forget()
                self.status.configure(text=f"Update fehlgeschlagen: {value}", text_color=ui.DANGER)
                self.main_btn.configure(state="normal", text="Download-Seite öffnen",
                                        command=self._open_page)
                self.later_btn.configure(state="normal", text="Schließen")
                return
        self.root.after(100, self._poll)


class StartScreen:
    def __init__(self, root, on_host, on_client):
        self.frame = ctk.CTkFrame(root, fg_color=ui.BG)
        self.frame.pack(fill="both", expand=True)
        ui.header(self.frame, "HopGrid", "Fernzugriff im lokalen Netz – verschlüsselt, ohne Cloud")

        body = ctk.CTkFrame(self.frame, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=ui.S4, pady=(ui.S2, ui.S4))
        ui.label(body, "Was möchtest du tun?", "h2").pack(anchor="w", pady=(0, ui.S3))
        host_card = ui.ChoiceCard(body, "share", "Diesen Rechner freigeben",
                                  "Jemand anderes darf diesen Bildschirm sehen und steuern.",
                                  on_host).pack(fill="x", pady=(0, ui.S3))
        client_card = ui.ChoiceCard(body, "connect", "Mit anderem Rechner verbinden",
                                    "Einen freigegebenen Rechner im Netz sehen und steuern.",
                                    on_client).pack(fill="x")
        host_card.make_focusable()
        client_card.make_focusable()
        ui.label(body, f"Version {VERSION}", "small", ui.MUTED).pack(anchor="e", pady=(ui.S2, 0))

    def destroy(self):
        self.frame.destroy()


def main():
    enable_dpi_awareness()  # vor dem ersten Fenster, sonst unscharf und Maus-Versatz
    args = parse_args()
    ui.setup()
    root = ui.create_root()
    App(root, args)
    root.mainloop()


if __name__ == "__main__":
    main()
