# FOMOD Patch Auto-Tick - Mod Organizer 2 plugin by tonycubed2
#
# When a FOMOD installer page shows patch options, this plugin reads the
# plugin files (.esp/.esm/.esl) each option would install, looks at their
# masters, and ticks the option when every master it needs from OTHER mods
# is active in your load order. Options the FOMOD author already checks
# against your load order are left to the FOMOD. A master that most options
# share (the mod a patch collection belongs to) does not count as evidence.
# A ticked-by-default patch whose own outside master is missing gets
# unticked (installing it would cause a missing-master crash).
#
# Options that install no plugin file (only meshes, scripts, ini, ...) are
# left alone: there is no master list to check them against.
#
# It works with MO2's own FOMOD installer (installer_fomod.dll) and with
# FOMOD Plus (which replaces it). It does not install anything itself: it
# only watches the installer window.

import logging
import re
import struct
import xml.etree.ElementTree as ET

import mobase
from PyQt6 import sip
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QCheckBox,
    QGroupBox,
    QRadioButton,
    QStackedWidget,
)

log = logging.getLogger("FomodPatchAutoTick")


PLUGIN_EXTS = (".esp", ".esm", ".esl")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _tag(el):
    t = el.tag
    if "}" in t:
        t = t.split("}", 1)[1]
    return t.lower()


def _children(el, name):
    return [c for c in el if _tag(c) == name]


def _child(el, name):
    for c in el:
        if _tag(c) == name:
            return c
    return None


def _attr(el, name, default=""):
    for k, v in el.attrib.items():
        if k.lower() == name.lower():
            return v
    return default


def _norm(s):
    return (s or "").strip()


def _read_masters(path):
    """Return the master list (MAST records) of a Bethesda plugin file."""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
            if len(head) < 20 or head[:4] != b"TES4":
                return None
            size = struct.unpack_from("<I", head, 4)[0]
            # Oblivion uses a 20 byte record header, later games 24.
            if head[20:24] == b"HEDR":
                f.seek(20)
            data = f.read(size)
    except OSError:
        return None

    masters = []
    i = 0
    big = None
    while i + 6 <= len(data):
        typ = data[i:i + 4]
        sz = struct.unpack_from("<H", data, i + 4)[0]
        i += 6
        if typ == b"XXXX":
            big = struct.unpack_from("<I", data, i)[0]
            i += sz
            continue
        if big is not None:
            sz = big
            big = None
        if typ == b"MAST":
            masters.append(data[i:i + sz].split(b"\0", 1)[0].decode("cp1252", "replace"))
        i += sz
    return masters


def _parse_xml(path):
    with open(path, "rb") as f:
        raw = f.read()
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        pass
    for enc in ("utf-16", "utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
            # drop the xml declaration, its encoding no longer matches
            if text.lstrip().startswith("<?xml"):
                text = text[text.index("?>") + 2:]
            return ET.fromstring(text)
        except (UnicodeError, ET.ParseError, ValueError):
            continue
    raise ValueError("cannot parse ModuleConfig.xml")


# --------------------------------------------------------------------------
# the plugin
# --------------------------------------------------------------------------
class FomodPatchAutoTick(mobase.IPluginInstallerSimple):
    def __init__(self):
        super().__init__()
        self._organizer = None
        self._timer = None
        self._reset()

    # ---- IPlugin ---------------------------------------------------------
    def init(self, organizer):
        self._organizer = organizer
        self._open_log()
        self._timer = QTimer()
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._poll)
        return True

    def name(self):
        return "FOMOD Patch Auto-Tick"

    def localizedName(self):
        return "FOMOD Patch Auto-Tick"

    def author(self):
        return "tonycubed2"

    def description(self):
        return ("Ticks FOMOD patch options automatically when the mods they "
                "patch are active in your load order.")

    def version(self):
        return mobase.VersionInfo(3, 0, 0, mobase.ReleaseType.FINAL)

    def settings(self):
        return []

    def _open_log(self):
        # Own log file in MO2's plugins folder (fresh each time MO2 starts), so
        # what the plugin did can be checked without digging for MO2's log.
        # (MO2 runs single-file plugins without __file__, so use MO2's folder.)
        try:
            import os
            from PyQt6.QtCore import QCoreApplication
            path = os.path.join(QCoreApplication.applicationDirPath(), "plugins",
                                "FomodPatchAutoTick.log")
            for h in list(log.handlers):
                log.removeHandler(h)
            fh = logging.FileHandler(path, mode="w", encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                              "%H:%M:%S"))
            log.addHandler(fh)
            log.setLevel(logging.INFO)
            log.info("FOMOD Patch Auto-Tick loaded")
        except Exception:
            pass

    # ---- IPluginInstaller --------------------------------------------------
    def priority(self):
        # Must be asked before the FOMOD installer (90 or 110; FOMOD Plus 999). We never
        # accept the archive, so the FOMOD installer still does the install.
        return 5000

    def isManualInstaller(self):
        return False

    def onInstallationStart(self, archive, reinstallation, current_mod):
        self._stop()

    def onInstallationEnd(self, result, new_mod):
        self._stop()

    def isArchiveSupported(self, tree):
        try:
            fomod_dir = self._find_fomod_dir(tree)
            if fomod_dir is not None and fomod_dir.find(
                    "ModuleConfig.xml", mobase.FileTreeEntry.FILE) is not None:
                self._stop()
                self._tree = tree
                self._fomod_dir = fomod_dir
                if self._timer is not None:
                    self._timer.start()
        except Exception:
            log.exception("isArchiveSupported failed")
        return False

    def install(self, name, tree, version, nexus_id):
        return mobase.InstallResult.NOT_ATTEMPTED

    # ---- state -------------------------------------------------------------
    # MO2's installer names every option button "choice"; FOMOD Plus names
    # them "[step:group] Group-Option".
    _PLUS_CHOICE = re.compile(r"^\[\d+:\d+\] ")

    def _is_choice(self, button):
        name = button.objectName()
        if self._plus:
            return bool(self._PLUS_CHOICE.match(name))
        return name == "choice"

    def _reset(self):
        self._tree = None
        self._fomod_dir = None
        self._dialog = None
        self._stack = None
        self._plus = False
        self._decisions = {}
        self._applied = set()

    def _stop(self):
        if self._timer is not None:
            self._timer.stop()
        self._reset()

    def _find_fomod_dir(self, tree):
        entry = tree.find("fomod", mobase.FileTreeEntry.DIRECTORY)
        if entry is not None:
            return entry
        entries = list(tree)
        if len(entries) == 1 and entries[0].isDir():
            return self._find_fomod_dir(entries[0])
        return None

    # ---- watching the installer window ---------------------------------------
    def _poll(self):
        try:
            if self._dialog is not None:
                # the installer deletes its window when it closes
                if sip.isdeleted(self._dialog) or not self._dialog.isVisible():
                    self._stop()
                return
            for w in QApplication.topLevelWidgets():
                if not w.isVisible():
                    continue
                # MO2's own FOMOD installer
                if w.objectName() == "FomodInstallerDialog":
                    self._attach(w, plus=False)
                    return
                # FOMOD Plus (Nexus mod by clearing), which replaces MO2's installer
                if w.metaObject().className() == "FomodInstallerWindow":
                    self._attach(w, plus=True)
                    return
        except Exception:
            log.exception("poll failed")
            self._stop()

    def _attach(self, dialog, plus):
        self._plus = plus
        if plus:
            # FOMOD Plus: its one QStackedWidget holds one page per install step
            stack = dialog.findChild(QStackedWidget)
        else:
            stack = dialog.findChild(QStackedWidget, "stepsStack")
        if stack is None:
            log.warning("FOMOD window found but no option pages, skipping")
            self._stop()
            return
        self._dialog = dialog
        self._stack = stack
        self._build_decisions()
        stack.currentChanged.connect(self._page_changed)
        QTimer.singleShot(0, self._apply)

    def _page_changed(self, _index):
        # let the installer finish setting up the page first
        QTimer.singleShot(0, self._apply)

    # ---- reading the FOMOD -------------------------------------------------
    def _build_decisions(self):
        self._decisions = {}
        manager = self._manager()
        cfg_entry = self._fomod_dir.find("ModuleConfig.xml", mobase.FileTreeEntry.FILE)
        cfg_path = manager.extractFile(cfg_entry, True)
        if not cfg_path:
            log.warning("could not extract ModuleConfig.xml")
            return
        root = _parse_xml(cfg_path)
        data_root = self._fomod_dir.parent()

        # options: (step, group, option) -> {"files": [...], "flags": {..}}
        options = {}
        steps = _child(root, "installsteps")
        for step in (_children(steps, "installstep") if steps is not None else []):
            sname = _norm(_attr(step, "name"))
            groups = _child(step, "optionalfilegroups")
            for group in (_children(groups, "group") if groups is not None else []):
                gname = _norm(_attr(group, "name"))
                plugins = _child(group, "plugins")
                for plug in (_children(plugins, "plugin") if plugins is not None else []):
                    pname = _norm(_attr(plug, "name"))
                    key = (sname, gname, pname)
                    opt = options.setdefault(key, {"files": [], "flags": {}, "conditional": False})
                    # The FOMOD author already decides this option from the
                    # load order (typeDescriptor > dependencyType with patterns):
                    # leave it to the author's own check.
                    td = _child(plug, "typedescriptor")
                    if td is not None and _child(td, "dependencytype") is not None:
                        opt["conditional"] = True
                    files = _child(plug, "files")
                    if files is not None:
                        opt["files"].extend(self._sources(files))
                    flags = _child(plug, "conditionflags")
                    for fl in (_children(flags, "flag") if flags is not None else []):
                        opt["flags"][_norm(_attr(fl, "name"))] = _norm(fl.text)

        patterns = []
        cfi = _child(root, "conditionalfileinstalls")
        pats = _child(cfi, "patterns") if cfi is not None else None
        for pat in (_children(pats, "pattern") if pats is not None else []):
            deps = _child(pat, "dependencies")
            files = _child(pat, "files")
            if deps is not None and files is not None:
                patterns.append((deps, self._sources(files)))

        # which archive plugin files belong to which option
        plugin_list = self._organizer.pluginList()
        opt_plugins = {}
        for key, opt in options.items():
            # Only the option's own files count. Files that conditional installs
            # add from flags depend on choices made on other pages too, so they
            # are no evidence about this one option.
            srcs = list(opt["files"])
            entries = []
            for src in srcs:
                entries.extend(self._plugin_entries(data_root, src))
            opt_plugins[key] = entries

        # extract every plugin file once and read its masters
        all_entries = {}
        for entries in opt_plugins.values():
            for e in entries:
                all_entries[e.path().lower()] = e
        masters_of = {}
        if all_entries:
            keys = list(all_entries.keys())
            paths = manager.extractFiles([all_entries[k] for k in keys], True)
            if len(paths) == len(keys):
                for k, p in zip(keys, paths):
                    masters_of[k] = _read_masters(p)
            else:
                log.warning("could not extract the patch plugin files")
                return

        # plugin names shipped in this archive (the mod's own files)
        own = set()
        for e in self._walk(data_root):
            if e.isFile() and e.name().lower().endswith(PLUGIN_EXTS):
                own.add(e.name().lower())

        game = self._organizer.managedGame()
        base = set()
        for getter in ("primaryPlugins", "DLCPlugins", "CCPlugins"):
            try:
                base.update(n.lower() for n in getattr(game, getter)())
            except Exception:
                pass

        def outside_masters(entries):
            out = {}
            for e in entries:
                for m in (masters_of.get(e.path().lower()) or []):
                    ml = m.lower()
                    if ml not in own and ml not in base:
                        out[ml] = m
            return out

        # A patch collection's patches all master the mod they belong to (for
        # example every Grand Solitude patch masters Grand Solitude's own
        # plugin). That shared master says nothing about which mod a single
        # patch is for, so it is not used as evidence: a master counts only if
        # fewer than half of the options with plugin files need it.
        per_option = {k: outside_masters(v) for k, v in opt_plugins.items()}
        with_plugins = [k for k, v in per_option.items() if v]
        uses = {}
        for k in with_plugins:
            for ml in per_option[k]:
                uses[ml] = uses.get(ml, 0) + 1
        shared = {ml for ml, n in uses.items()
                  if n >= 2 and n * 2 >= len(with_plugins)}
        if shared:
            log.info("FOMOD: masters shared by most options (not used as evidence): %s",
                     ", ".join(sorted(shared)))

        skipped = 0
        for key, entries in opt_plugins.items():
            if options[key]["conditional"]:
                skipped += 1
                continue
            outside = {ml: m for ml, m in per_option[key].items() if ml not in shared}
            outside = set(outside.values())
            if not outside:
                continue
            missing = [m for m in sorted(outside)
                       if plugin_list.state(m) != mobase.PluginState.ACTIVE]
            self._decisions[key] = (not missing, sorted(outside), missing)

        log.info("FOMOD opened: checked %d options, %d patch options found, "
                 "%d left to the FOMOD's own checks",
                 len(options), len(self._decisions), skipped)
        for key, (ok, outside, missing) in sorted(self._decisions.items()):
            if ok:
                log.info("  [have]    %s / %s / %s  (needs %s)",
                         key[0], key[1], key[2], ", ".join(outside))
            else:
                log.info("  [missing] %s / %s / %s  (missing %s)",
                         key[0], key[1], key[2], ", ".join(missing))

    def _sources(self, files_el):
        out = []
        for f in files_el:
            t = _tag(f)
            if t in ("file", "folder"):
                src = _attr(f, "source")
                if src:
                    out.append((t, src.replace("/", "\\").strip("\\")))
        return out

    def _plugin_entries(self, data_root, src):
        kind, path = src
        entry = data_root.find(path)
        if entry is None:
            return []
        if entry.isFile():
            return [entry] if entry.name().lower().endswith(PLUGIN_EXTS) else []
        return [e for e in self._walk(entry)
                if e.isFile() and e.name().lower().endswith(PLUGIN_EXTS)]

    def _walk(self, tree):
        out = []
        stack = [tree]
        while stack:
            t = stack.pop()
            for e in t:
                if e.isDir():
                    stack.append(e)
                else:
                    out.append(e)
        return out

    def _pattern_hits(self, deps, flags, plugin_list):
        """True when this option's flags (plus your load order) trigger the pattern."""
        touched = [False]

        def ev(el):
            op = _attr(el, "operator", "And").lower()
            results = []
            for c in el:
                t = _tag(c)
                if t == "flagdependency":
                    name = _norm(_attr(c, "flag"))
                    val = _norm(_attr(c, "value"))
                    if name in flags:
                        touched[0] = True
                        results.append(flags[name] == val)
                    else:
                        results.append(True)  # set by another option, unknown
                elif t == "filedependency":
                    want = _attr(c, "state", "Active").lower()
                    st = plugin_list.state(_attr(c, "file"))
                    if want == "active":
                        results.append(st == mobase.PluginState.ACTIVE)
                    elif want == "inactive":
                        results.append(st == mobase.PluginState.INACTIVE)
                    else:
                        results.append(st == mobase.PluginState.MISSING)
                elif t == "dependencies":
                    results.append(ev(c))
                else:
                    results.append(True)  # game / script extender version checks
            if not results:
                return True
            return any(results) if op == "or" else all(results)

        hit = ev(deps)
        return hit and touched[0]

    # ---- ticking -------------------------------------------------------------
    def _apply(self):
        try:
            if self._stack is None or sip.isdeleted(self._stack):
                return
            page = self._stack.currentWidget()
            if not isinstance(page, QGroupBox):
                return
            step = _norm(page.title())
            for group in page.findChildren(QGroupBox):
                gname = _norm(group.title())
                buttons = [b for b in group.findChildren(QAbstractButton)
                           if self._is_choice(b)]
                radios = []
                for b in buttons:
                    key = (step, gname, _norm(b.text()))
                    dec = self._decisions.get(key)
                    if dec is None or key in self._applied or not b.isEnabled():
                        continue
                    ok, outside, missing = dec
                    if isinstance(b, QRadioButton):
                        if ok:
                            radios.append((key, b, outside))
                        continue
                    if isinstance(b, QCheckBox):
                        self._applied.add(key)
                        if ok and not b.isChecked():
                            b.click()
                            b.setToolTip("Auto-ticked: you have " + ", ".join(outside))
                            log.info("auto-ticked '%s' (have %s)", key[2], ", ".join(outside))
                        elif not ok and b.isChecked():
                            b.click()
                            b.setToolTip("Auto-unticked: missing " + ", ".join(missing))
                            log.info("auto-unticked '%s' (missing %s)", key[2], ", ".join(missing))
                # radio group: pick the one choice whose mods you have
                if len(radios) == 1:
                    key, b, outside = radios[0]
                    if not b.isChecked():
                        b.click()
                        b.setToolTip("Auto-selected: you have " + ", ".join(outside))
                        log.info("auto-selected '%s' (have %s)", key[2], ", ".join(outside))
                for key, _b, _o in radios:
                    self._applied.add(key)
        except Exception:
            log.exception("apply failed")


def createPlugin():
    return FomodPatchAutoTick()
