"""The hub: the overview of all projects, one project's view, and the loop that drives both."""

import os
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import __version__
from .config import STARTER_CONFIG, cannot_read, clean_path, complete_path, find_root, from_home, load_registry, on_disk, load_settings, save_registry, save_settings
from .output import Printer, clock, emit, paint, state, warn
from .project import Project
from . import update
from .ui import (
    BAR_BADGE, BAR_DOT, BAR_LABEL, BAR_TAG, BAR_TRANSPORT, KEY_HELP, OVERVIEW_HELP, OVERVIEW_KEYS, ROW_SELECTED, SETTINGS_HELP,
    SETTINGS_KEYS, WATCH_DOTS, Panel, Screen, choice_rows, segments_length, shorten, spread, styled,
)


# Seconds between steps of the watch-mode badge's dots
DOTS_SECONDS = 0.5


class App:
    """The hub: an overview of all remembered projects, and one project's view at a time.

    Everything runs in one loop: keys are handled, then every project gets a
    tick. Projects with watch mode on therefore keep syncing whichever view is
    shown. One long sync holds up the other projects, but not the screen (see while_waiting).
    """

    def __init__(self, registry: Path, verbose: bool = False, screen: Screen | None = None):
        self.registry = registry
        self.screen = screen or Screen()
        self.pretty = not verbose
        self.view: Project | None = None  # None shows the overview
        self.selected = 0
        self.panel = Panel("", OVERVIEW_KEYS)
        self.notes: list[str] = []  # lines under the overview table, until the next key press
        self.choices: list[str] = []  # what Tab could complete to, shown below the buttons while asking
        self.settings_file = registry.parent / "settings.toml"
        self.settings = load_settings(self.settings_file)
        self.settings_panel = Panel("settings", SETTINGS_KEYS)
        self.in_settings = False  # the settings screen is shown (self.view is None meanwhile)
        # Lines under the settings, until the next key press; a (text, color) pair has its own color
        self.settings_notes: list[str | tuple[str, str]] = []
        self.latest: tuple[str | None, str] | None = None  # the version on GitHub, and when that was checked
        self.updated_to = ""  # the version installed by u; it is used from the next start
        self.update_note = ""  # set from a background thread when GitHub has a newer version
        self._update_found = False
        self._drawn_rows = 0
        self._list_height = 0  # rows of a project's list that fit on screen
        self._resized = False  # set by the resize signal; the redraw happens in the loop
        self._last_dots = time.monotonic()  # when the watch-mode badge last moved on
        self.quitting = False  # q was pressed during a sync: it was cancelled, and the loop stops
        # Under the spelling on disk, which the file watcher reports; two spellings of one folder are one project
        roots = dict.fromkeys(on_disk(root) for root in load_registry(registry))
        self.projects = [Project(root, self) for root in roots]
        self.sort()

    # --- projects

    def sort(self):
        """Keep the overview in alphabetical order, with the highlight on the same project."""
        highlighted = self.projects[self.selected] if self.selected < len(self.projects) else None
        self.projects.sort(key=lambda project: (project.name.lower(), str(project.root)))
        if highlighted is not None:
            self.selected = self.projects.index(highlighted)

    def register(self, root: Path) -> Project:
        """Remember a project (if it is new) and return it."""
        root = on_disk(root)
        for project in self.projects:
            if project.root == root:
                return project
        project = Project(root, self)
        self.projects.append(project)
        self.sort()
        self.save()
        return project

    def remove(self, project: Project):
        """Forget a project. Its files, local and remote, are not touched."""
        project.close()
        project.stop_probe()
        self.projects.remove(project)
        self.selected = max(0, min(self.selected, len(self.projects) - 1))
        self.save()

    def save(self):
        save_registry(self.registry, [project.root for project in self.projects])

    def activate(self, project: Project):
        """Make a project the one whose rsync output and warnings are being recorded."""
        state.output = project
        state.pretty = self.pretty and project.gnu

    # --- drawing

    def show_line(self, project: Project, text: str):
        """A project added a line to its list; print it if the end of that list is on screen."""
        if self.view is not project:
            return
        if project.scroll:
            project.scroll += 1  # keep showing the same lines while scrolled back
            self.draw()
        else:
            print(text, flush=True)

    def while_waiting(self, project: Project, seconds: float) -> bool:
        """rsync is running for `project`: show for how long, keep the screen usable, and cancel on Esc.

        Moving around works as usual, and so does anything that stays on this
        computer, such as editing another project's config (see navigate). A key
        that would run rsync is answered with a note, since only one rsync runs at
        a time. q cancels and then quits.
        """
        self.after_resize()
        base = project.panel.state.split("  ·  ")[0]
        if seconds >= 3:
            project.panel.state = f"{base}  ·  {int(seconds)}s, Esc cancels"
            self.refresh(project)
        cancel = self.quitting
        while (key := self.screen.read_key(0)) is not None:
            if key == "esc":
                cancel = True
                project.watch_queued = False  # watch on would start with the sync just cancelled
                project.sync_switches()
            elif key == "q":
                self.quitting = cancel = True
            else:
                self.navigate(key, project)
        return cancel

    def navigate(self, key: str, busy: Project):
        """Handle a key pressed while `busy` runs rsync: anything that does not run rsync itself.

        Editing or forgetting the busy project waits, since its sync uses what they change.
        Switching watch mode off runs no rsync, so it works for any project, the busy one too.
        Switching it on does (it catches up first), so that waits until the sync under way ends.
        """
        refused = f"{key} is not run while {busy.name} is busy; press it again once that is done, or Esc to cancel it."
        if self.in_settings:
            if key in ("b", "left", "h"):
                self.on_settings_key(key)
            return
        target = self.view or (self.projects[self.selected] if self.projects else None)
        if key == "w" and target is not None and target.watching:
            if target is busy:
                busy.stop_watch(running=True)
                if self.view is None:
                    self.notes = [f"{busy.name}: watch off; the sync under way still finishes, or Esc cancels it."]
                    self.draw()
            elif self.view is None:
                self.on_overview_key(key)
            else:
                self.on_project_key(key)
        elif key == "w" and target is not None and not target.error:
            target.watch_queued = not target.watch_queued
            target.sync_switches()
            note = (f"watch goes on once the sync under way ends ({'w again or Esc drops that' if target is busy else 'w again drops that'})"
                    if target.watch_queued else "watch stays off")
            if self.view is None:
                self.notes = [f"{target.name}: {note}."]
                self.draw()
            else:
                self.activate(target)
                emit(note, "dim")
                self.refresh(target)
        elif self.view is None:
            highlighted = target
            if key in ("up", "k", "down", "j", "a", "h", ",") or (key in ("e", "x") and highlighted is not busy):
                self.on_overview_key(key)
            elif key in ("o", "\r", "\n", "right") and highlighted:
                self.open(highlighted)
            elif key in OVERVIEW_HELP:
                self.notes = [refused]
                self.draw()
        elif key in ("b", "left", "up", "down", "pageup", "pagedown", "home", "end", "h", "p", "l") or (
                key == "e" and self.view is not busy):
            self.on_project_key(key)
        elif key in KEY_HELP:
            self.view.line(f"{clock()}  " + paint(refused, "yellow"))
        # Whatever ran here may have made another project the one receiving output; rsync's goes to busy
        self.activate(busy)

    def after_resize(self):
        """Redraw if the terminal changed size. Called from the loops, never from the signal handler:
        drawing there could land in the middle of another write and garble the screen."""
        if self._resized:
            self._resized = False
            self.draw(clear=True)

    def refresh(self, project: Project | None = None):
        """Redraw the fixed rows if what changed is visible."""
        if self.view is None or project is None or project is self.view:
            self.draw()

    def draw(self, clear: bool = False):
        if self.in_settings:
            self.draw_settings()
        elif self.view is None:
            self.draw_overview()
        else:
            self.draw_project(clear)

    def summarize(self):
        """Fill the overview's status bar from the state of all projects."""
        watching = sum(project.watching for project in self.projects)
        offline = sum(project.offline for project in self.projects)
        broken = sum(bool(project.error) for project in self.projects)
        count = len(self.projects)
        self.panel.name = f"{count} project" + ("" if count == 1 else "s")
        parts = [f"{watching} watching"] if watching else []
        parts += [f"{offline} offline"] if offline else []
        parts += [f"{broken} with a problem"] if broken else []
        self.panel.state = ", ".join(parts) or "nothing watching"
        self.panel.level = "problem" if offline or broken else ("ok" if watching else "busy")
        self.panel.mode = "offline" if offline else "idle"
        changes = sum(project.changes for project in self.projects)
        self.panel.detail = f"{changes} changes" if changes else ""
        self.panel.switches = {"v": not self.pretty}

    def table_rows(self, width: int) -> list[str]:
        """The overview: one row per project, the highlighted one marked."""
        if not self.projects:
            return [paint("  No projects yet. Press a to add this folder or another one.", "dim")]
        name_width = min(max(len(project.name) for project in self.projects), 28)
        return [self.overview_row(project, name_width, width, index == self.selected)
                for index, project in enumerate(self.projects)]

    def overview_row(self, project: Project, name_width: int, width: int, selected: bool) -> str:
        """One project in the overview. When narrow, the remote is shortened, then the changes count
        goes, then the remote, then the state is shortened; the WATCHING badge always stays."""
        left = [(" › " if selected else "   ", "1;97"), (project.name[:name_width].ljust(name_width), "1;97")]
        remote = [("   ", ""), (f" {project.panel.transport.upper()} ", BAR_TRANSPORT),
                  (f" {project.remote}", "38;5;250")] if project.remote else []
        status = f" {project.panel.state}"
        changes = [("   ", ""), (f" {project.changes} changes ", BAR_TAG)] if project.changes else []
        # Last, at the right edge, where it is easy to scan for
        badge = [("   ", ""), (f" {BAR_LABEL['watch']} ", BAR_BADGE["watch"])] if project.watching else []

        def over() -> int:  # with at least three spaces between the two halves
            return segments_length(left + remote + changes + badge) + 3 + 1 + len(status) + 1 - width

        def shorten_remote(shortest: int) -> list[tuple[str, str]]:  # unless that leaves less than shortest
            if not remote or over() <= 0 or len(remote[2][0]) - over() < shortest:
                return remote
            return remote[:2] + [(shorten(remote[2][0], len(remote[2][0]) - over()), remote[2][1])]

        remote = shorten_remote(20)
        if over() > 0:
            changes = []
        remote = shorten_remote(8)
        if over() > 0:
            remote = []
        if over() > 0:
            room = len(status) - over()
            status = shorten(status, room) if room >= 3 else ""
        right = [("●", BAR_DOT[project.panel.level]), (status, "38;5;255"), *changes, *badge, (" ", "")]
        return styled(spread(left + remote, right, width), ROW_SELECTED if selected else "")

    def draw_overview(self):
        size = self.screen.size()
        width = size.columns
        self._drawn_rows = 0  # the next project view starts from a cleared screen
        self.summarize()
        notes = [paint(f" {note}"[:max(width - 1, 0)], "dim") for note in self.notes]
        if self.update_note:
            notes.append(paint(f" {self.update_note}"[:max(width - 1, 0)], "yellow"))
        header = self.panel.header_rows(width)
        rows = (header + self.choices_shown(width, size.lines - len(header)) + self.table_rows(width)
                + [""] + notes)[:size.lines]
        fixed = "".join(f"\033[{row};1H\033[2K{text}" for row, text in enumerate(rows, 1))
        below = f"\033[{len(rows) + 1};1H\033[J" if len(rows) < size.lines else ""
        title = f"\033]0;xsync: {self.panel.state}\007"
        self.screen.write(f"\033[r{fixed}{below}{title}")

    def settings_rows(self) -> list[str]:
        """What the settings screen lists: versions, where xsync came from, and the update check."""
        folder = update.install_folder()
        if self.latest is None:
            on_github = "not checked yet; press c"
        elif self.latest[0] is None:
            on_github = f"could not reach GitHub at {self.latest[1]}"
        elif self.updated_to:
            on_github = f"{self.latest[0]}, installed; quit and start xsync again to use it"
        elif update.is_newer(self.latest[0]):
            on_github = f"{self.latest[0]}, newer than yours (checked {self.latest[1]})"
        else:
            on_github = f"{self.latest[0]}, you are up to date (checked {self.latest[1]})"
        at_start = "on" if self.settings["check_for_updates"] else "off"
        if update.check_disabled():
            at_start = f"off: {update.OPT_OUT} is set"
        rows = [
            ("version", f"xsync {__version__}"),
            ("installed", f"from {folder}" if folder else "not from a checkout, so it cannot update itself"),
            ("on GitHub", on_github),
            ("at start", f"check for a newer version: {at_start}"),
            ("settings", str(self.settings_file)),
        ]
        return [f"{label.ljust(10)} {value}" for label, value in rows]

    def update_available(self) -> bool:
        return self.latest is not None and update.is_newer(self.latest[0]) and not self.updated_to

    def draw_settings(self):
        size = self.screen.size()
        width = size.columns
        self._drawn_rows = 0
        panel = self.settings_panel
        newer = self.update_available()
        if self.updated_to:
            panel.state, panel.level = f"updated to {self.updated_to}, restart to use it", "ok"
        elif newer:
            panel.state, panel.level = f"update available: {self.latest[0]}", "busy"
        else:
            panel.state, panel.level = f"xsync {__version__}", "ok"
        panel.switches = {"a": self.settings["check_for_updates"] and not update.check_disabled()}
        panel.highlights = {"u"} if newer else set()
        body = [paint(f" {row}"[:max(width - 1, 0)], "dim") for row in self.settings_rows()]
        if newer:
            headline = f" ▲ Update available: xsync {self.latest[0]} (you have {__version__}). Press u to update."
            body = [paint(headline[:max(width - 1, 0)], "yellow"), ""] + body
        elif self.updated_to:
            headline = f" ✓ Updated to xsync {self.updated_to}. Quit (q) and start xsync again to use it."
            body = [paint(headline[:max(width - 1, 0)], "green"), ""] + body
        notes = []
        for note in self.settings_notes:
            text, color = note if isinstance(note, tuple) else (note, "dim")
            notes.append(paint(f" {text}"[:max(width - 1, 0)], color))
        header = panel.header_rows(width)
        rows = (header + self.choices_shown(width, size.lines - len(header)) + body + [""] + notes)[:size.lines]
        fixed = "".join(f"\033[{row};1H\033[2K{text}" for row, text in enumerate(rows, 1))
        below = f"\033[{len(rows) + 1};1H\033[J" if len(rows) < size.lines else ""
        self.screen.write(f"\033[r{fixed}{below}\033]0;xsync: settings\007")

    def choices_shown(self, width: int, room: int) -> list[str]:
        """The Tab choices as a grid, with a line under them; nothing when there are none."""
        if not self.choices:
            return []
        grid = choice_rows(self.choices, width, max(room - 3, 1))
        return grid + [paint("─" * max(width - 1, 0), "dim")]

    def draw_project(self, clear: bool = False):
        """The fixed rows of the project on screen; its list scrolls in the region below them."""
        project = self.view
        size = self.screen.size()
        rows = project.panel.header_rows(size.columns)
        if project.scroll:  # say so where the problem line normally is
            hint = f" ↑ scrolled back, {project.scroll} line(s) below   ↓ PgDn: forward   End: back to the newest"
            rows[-2] = paint(hint[:max(size.columns - 1, 0)], "yellow")
        # The header grows when the buttons wrap; start over rather than draw over the list
        clear = clear or len(rows) != self._drawn_rows
        self._drawn_rows = len(rows)
        top = len(rows) + 1
        self._list_height = max(size.lines - top, 0)  # the last row stays free for the next line
        # Setting the scroll region moves the cursor, so save and restore it
        start = "\033[2J" if clear else "\0337"
        end = "\0338"
        fixed = "".join(f"\033[{row};1H\033[2K{text}" for row, text in enumerate(rows, 1))
        title = f"\033]0;xsync {project.name}: {project.panel.state}\007"
        shown = ""
        if clear or project.scroll:
            # Draw the part of the list that belongs on screen: its end, or further back when scrolled
            last = max(len(project.log) - project.scroll, 0)
            window = list(project.log)[max(last - self._list_height, 0):last]
            shown = "".join(f"\033[{top + offset};1H\033[2K" for offset in range(self._list_height + 1))
            shown += "".join(f"\033[{top + offset};1H{line}" for offset, line in enumerate(window))
            if clear:  # new lines continue right below
                end = f"\033[{top + len(window)};1H"
        self.screen.write(f"{start}\033[{top};{size.lines}r{fixed}{shown}{end}{title}")

    def scroll_list(self, lines: int):
        """Scroll the list of the project on screen: positive goes back, negative forward."""
        project = self.view
        furthest = max(len(project.log) - self._list_height, 0)
        position = max(0, min(project.scroll + lines, furthest))
        if position != project.scroll:
            project.scroll = position
            self.draw(clear=position == 0)  # at the end again: follow new lines

    # --- input

    def ask(self, label: str, text: str = "", complete=None, suggest=None) -> str | None:
        """Read a line of text on the message row, starting from `text`. Returns None if cancelled with Esc.

        With complete (a function from the text so far to the completed text and the
        names that still fit), Tab completes, and the names are shown when several fit.
        When nothing fits, suggest (a function from the text to an alternative, or None)
        may offer something else, which the next Tab switches to.
        """
        panel = self.view.panel if self.view else self.settings_panel if self.in_settings else self.panel
        previous = (panel.message, panel.message_color)
        keys = "Tab completes, Enter to confirm, Esc to cancel" if complete else "Enter to confirm, Esc to cancel"
        hint = keys
        alternative = None
        while True:
            panel.message, panel.message_color = f"{label}: {text}▏   {hint}", "bold"
            self.draw()
            key = self.screen.read_key(0.5)
            self.after_resize()
            if key is None:
                continue
            if key in ("\r", "\n"):
                break
            if key == "esc":
                text = None
                break
            hint = keys
            offered, alternative = alternative, None
            if key == "\t" and complete:
                if offered:  # the Tab right after a suggestion takes it
                    text = offered
                try:
                    completed, options = complete(text)
                    if suggest and not options and completed == text:
                        alternative = suggest(text)
                except PermissionError as error:
                    self.choices = []
                    hint = cannot_read(error)
                    continue
                # Several fit: listed in full below the buttons, and kept there while typing on.
                # A project's list cannot make room, so there they go on this line, as far as it reaches.
                self.choices = options if self.view is None else []
                if options:
                    hint = f"{len(options)} fit, listed below" if self.view is None else "  ".join(options)
                elif completed == text:
                    hint = f"no match here; Tab for {alternative}" if alternative else "no match"
                text = completed
            elif key in ("\x7f", "\b"):
                text = text[:-1]
            elif key == "\x15":  # Ctrl+U
                text = ""
            elif len(key) == 1 and key.isprintable():
                text += key
        self.choices = []
        panel.message, panel.message_color = previous
        self.draw()
        return text

    def open(self, project: Project):
        self.view = project
        self.selected = self.projects.index(project)
        self.notes = []
        project.scroll = 0
        self.draw(clear=True)

    def back(self):
        self.view = None
        self.in_settings = False
        self.draw()

    # --- settings

    def open_settings(self):
        self.in_settings = True
        self.notes = []
        self.settings_notes = []
        self.draw()

    def check_now(self):
        self.settings_notes = ["checking GitHub…"]
        self.draw()
        self.found_version(update.latest_version())
        latest = self.latest[0]
        if latest is None:
            self.settings_notes = ["no answer from GitHub; is this computer online?"]
        elif self.updated_to or update.is_newer(latest):
            self.settings_notes = []  # the line at the top says it
        else:
            self.settings_notes = [self.up_to_date_note()]

    def up_to_date_note(self) -> tuple[str, str]:
        return f"✓ xsync {__version__} is up to date.", "green"

    def found_version(self, latest: str | None):
        """Remember what GitHub said; from the startup check's thread too, so nothing is drawn here."""
        self.latest = (latest, clock()[:5])
        self.update_note = "" if self.updated_to else update.update_note(latest) or ""

    def update_xsync(self):
        """Pull the checkout xsync was installed from and reinstall, once the user typed yes.

        Only when GitHub has a newer version: up to date, or GitHub out of reach, changes nothing.
        """
        if self.updated_to:
            self.settings_notes = [f"Already updated to {self.updated_to}. Quit (q) and start xsync again to use it."]
            return
        self.check_now()
        latest = self.latest[0]
        if latest is None:
            self.settings_notes = ["Could not reach GitHub, so it is not known whether there is a newer version. Nothing was changed."]
            return
        if not update.is_newer(latest):
            text, color = self.up_to_date_note()
            self.settings_notes = [(text[:-1] + "; nothing to update.", color)]
            return
        folder = update.install_folder()
        problem = update.why_not_update(folder)
        if problem:
            self.settings_notes = [f"Not updating: {problem}"]
            return
        answer = self.ask(f"update xsync {__version__} to {latest}: git pull and reinstall from {folder}? type yes")
        if (answer or "").strip().lower() != "yes":
            self.settings_notes = ["Not updated."]
            return
        self.settings_notes = [f"updating from {folder}…"]
        self.draw()
        ok, lines = update.run_update(folder)
        tail = lines[-12:]
        if ok:
            self.update_note = ""
            self.updated_to = latest
            self.settings_notes = tail
        else:
            self.settings_notes = tail + ["", "The update failed; nothing was changed in xsync as it runs now. See the lines above."]

    def on_settings_key(self, key: str):
        self.settings_notes = []
        if key in ("b", "esc", "left"):
            self.back()
            return
        if key == "c":
            self.check_now()
        elif key == "u":
            self.update_xsync()
        elif key == "a":
            self.settings["check_for_updates"] = not self.settings["check_for_updates"]
            save_settings(self.settings_file, self.settings)
        elif key == "h":
            self.settings_notes = [f"{keys.ljust(5)} {text}" for keys, text in SETTINGS_HELP.items()]
        self.draw()

    def toggle_verbose(self) -> str:
        """Switch between the summarized list and rsync's raw output, for all projects."""
        self.pretty = not self.pretty
        for project in self.projects:
            project.sync_switches()
        return "verbose off" if self.pretty else "verbose on: showing rsync's raw output"

    def add_project(self):
        """Add a folder as a project; a folder without a config gets a starter one to edit."""
        text = self.ask("project folder to add (type, paste or drag it here; . is the current folder)",
                        complete=lambda typed: complete_path(typed, Path.cwd()),
                        suggest=lambda typed: from_home(typed, Path.cwd()))
        if not text:
            return
        folder = Path(clean_path(text))
        try:
            os.listdir(folder)  # rather than is_dir(), which cannot tell a closed folder from a missing one
        except PermissionError as error:
            self.notes = [cannot_read(error)]
            return
        except OSError:
            self.notes = [f"Not a folder: {folder}"]
            return
        root = find_root(folder.resolve())
        created = root is None
        if created:
            root = folder.resolve()
            (root / ".xsync.toml").write_text(STARTER_CONFIG)
        project = self.register(root)
        self.selected = self.projects.index(project)
        if created:
            self.edit_config(project)
            self.notes.insert(0, f"Created {root / '.xsync.toml'}.")
        else:
            self.notes = [f"Added {project.name}."]

    def edit_config(self, project: Project):
        """Open the project's .xsync.toml in the user's editor, then read it again."""
        editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano")
        self.screen.suspend()
        try:
            subprocess.run([*editor, str(project.root / ".xsync.toml")])
            failed = ""
        except OSError as error:
            failed = f"Could not start the editor '{editor[0]}': {error}. Set $EDITOR to the one you use."
        finally:
            self.screen.resume()
            self._drawn_rows = 0  # the editor used the whole screen; start over
        project.reload()
        self.notes = [failed or f"{project.name}: {project.error or 'config reloaded'}"]
        self.draw(clear=True)

    def on_overview_key(self, key: str):
        self.notes = []
        project = self.projects[self.selected] if self.projects else None
        if key in ("up", "k"):
            self.selected = max(self.selected - 1, 0)
        elif key in ("down", "j"):
            self.selected = min(self.selected + 1, max(len(self.projects) - 1, 0))
        elif key == "a":
            self.add_project()
        elif key == "v":
            self.notes = [self.toggle_verbose()]
        elif key == "h":
            self.notes = [f"xsync {__version__}"] + [f"{keys.ljust(5)} {text}" for keys, text in OVERVIEW_HELP.items()]
        elif key == ",":
            self.open_settings()
            return
        elif project is None:
            pass
        elif key == "x":
            self.remove(project)
            self.notes = [f"Forgot {project.name}: it is off this list, and no file was touched. Add it back with a."]
        elif key == "e":
            self.edit_config(project)
            return
        elif key in ("o", "\r", "\n", "right"):
            self.open(project)
            return
        elif key in ("s", "m", "c", "w"):
            if project.error:
                self.notes = [f"{project.name}: {project.error}"]
            else:
                project.touched = True
                if key == "s":
                    project.sync()
                elif key == "m":
                    project.full_sync()
                elif key == "c":
                    project.compare()
                elif project.watching:
                    project.stop_watch()
                else:
                    project.start_watch()
                self.notes = [f"{project.name}: {project.panel.state}. Press o to see its list."]
        self.draw()

    def on_project_key(self, key: str):
        project = self.view
        if key in ("b", "esc", "left"):
            self.back()
            return
        page = max(self._list_height - 1, 1)
        scrolling = {"up": 1, "down": -1, "pageup": page, "pagedown": -page,
                     "home": len(project.log), "end": -len(project.log)}
        if key in scrolling:
            self.scroll_list(scrolling[key])
            return
        if project.scroll and key in KEY_HELP:  # anything else happens at the end of the list
            self.scroll_list(-len(project.log))
        self.activate(project)
        actions = {"s": project.sync, "m": project.full_sync, "c": project.compare, "i": project.show_status,
                   "r": lambda: project.check_connection(announce=True),
                   "w": lambda: project.stop_watch() if project.watching else project.start_watch()}
        if key == "h":
            project.show_help()
        elif key == "p":
            project.show_problems()
        elif key == "e":
            self.edit_config(project)
        elif key == "l":
            project.log.clear()
            project.scroll = 0
            self.draw(clear=True)
        elif key == "v":
            message = self.toggle_verbose()
            if self.pretty and not project.gnu:
                message = "the summarized output needs GNU rsync 3.x; this project stays verbose"
            emit(message, "dim")
            project.rest()
        elif key in actions or key == "f":
            if project.error:
                warn(project.error, "magenta")
            else:
                project.touched = True
                if key == "f":
                    text = self.ask("file or folder to sync (type, paste or drag it here)")
                    if text:
                        project.sync_one(text)
                else:
                    actions[key]()

    def check_for_update(self):
        """Look for a newer version on GitHub without holding up the screen; runs in its own thread."""
        self.found_version(update.latest_version())
        self._update_found = True  # the loop redraws; drawing from this thread could garble the screen

    def start_update_check(self) -> threading.Thread | None:
        """Check for a newer version in the background, unless that is switched off."""
        if not self.settings["check_for_updates"] or update.check_disabled():
            return None
        thread = threading.Thread(target=self.check_for_update, daemon=True)
        thread.start()
        return thread

    def animate(self, now: float):
        """Move the dots of the open project's WATCHING badge on, twice a second."""
        project = self.view
        if project is None or not project.watching or now - self._last_dots < DOTS_SECONDS:
            return
        self._last_dots = now
        project.panel.dots = (project.panel.dots + 1) % (WATCH_DOTS + 1)
        self.draw()  # only the fixed rows; the list below is left alone

    def run(self):
        """Show the overview and handle keys until quit."""
        self.start_update_check()
        try:
            with self.screen:
                if hasattr(signal, "SIGWINCH"):
                    signal.signal(signal.SIGWINCH, lambda *_: setattr(self, "_resized", True))
                # Nothing runs until a key is pressed: no compare, no sync, no connection
                self.draw()
                while True:
                    key = self.screen.read_key(0.1)
                    self.after_resize()
                    if self._update_found:
                        self._update_found = False
                        if self.view is None:
                            self.draw()  # the overview or the settings, both show it
                    if key == "q":
                        break
                    if key is not None:
                        if self.in_settings:
                            self.on_settings_key(key)
                        elif self.view is None:
                            self.on_overview_key(key)
                        else:
                            self.on_project_key(key)
                    for project in list(self.projects):
                        if project.watch_queued and not self.quitting:
                            project.watch_queued = False
                            project.touched = True
                            project.start_watch()
                    now = time.monotonic()
                    for project in list(self.projects):
                        if self.quitting:
                            break
                        project.tick(now)
                    if self.quitting:
                        break
                    self.animate(now)
        except KeyboardInterrupt:
            pass
        finally:
            state.output = Printer()
            for project in self.projects:
                project.close()
                project.stop_probe()
