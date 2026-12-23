# FOMOD Patch Auto-Tick - Mod Organizer 2 plugin by tonycubed2
#
# 1. While a FOMOD installer is open: reads the plugin files (.esp/.esm/.esl)
#    each option would install, looks at their masters, and ticks the option
#    when every master it needs from OTHER mods is active in your load order.
#    Options the FOMOD author already checks against your load order are left
#    to the FOMOD. A master that most options share (the mod a patch
#    collection belongs to) does not count as evidence. A ticked-by-default
#    patch whose own outside master is missing gets unticked (installing it
#    would cause a missing-master crash). When a mod is reinstalled, the
#    options it installed last time are ticked again.
#
# 2. Patch watcher (from version 4): remembers the patch options of every FOMOD
#    installed while the plugin runs (stored in that mod's meta.ini). Every
#    time a mod or plugin is installed, removed, enabled or disabled, it checks
#    them all again and lists patches that now apply, and that you did not
#    install, in MO2's Notifications (the warning icon in the toolbar). The fix
#    button reinstalls that mod from your downloads, or ignores that patch.
#
# Each part can be switched on or off in MO2: Settings > Plugins >
# FOMOD Patch Auto-Tick (from version 5).
#
# Options that install no plugin file (only meshes, scripts, ini, ...) are
# left alone: there is no master list to check them against.
#
# It works with MO2's own FOMOD installer (installer_fomod.dll) and with
# FOMOD Plus (which replaces it). It does not install anything itself: it
# only watches the installer window.

import json
import logging
import os
import re
import struct
import xml.etree.ElementTree as ET

import mobase
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QTimer
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QCheckBox,
    QGroupBox,
    QMessageBox,
    QRadioButton,
    QStackedWidget,
)

log = logging.getLogger("FomodPatchAutoTick")

PLUGIN_EXTS = (".esp", ".esm", ".esl")
RECORD_KEY = "fomod_record"
IGNORED_KEY = "ignored_patches"
ONE_CHOICE_GROUPS = ("selectexactlyone", "selectatmostone")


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


def _ser_deps(el):
    """FOMOD <dependencies> element -> small JSON-able tree."""
    items = []
    for c in el:
        t = _tag(c)
        if t == "filedependency":
            items.append({"f": _attr(c, "file"), "s": _attr(c, "state", "Active")})
        elif t == "flagdependency":
            items.append({"flag": _attr(c, "flag"), "v": _attr(c, "value")})
        elif t == "dependencies":
            items.append({"d": _ser_deps(c)})
        else:
            items.append({"x": 1})  # game / script extender version checks
    return {"op": _attr(el, "operator", "And"), "c": items}


def _eval_deps(d, plugin_list):
    """Evaluate a stored dependency tree against the load order as it is now.

    Flags depend on choices made inside the installer, which are not known
    outside it, so a flag test counts as not met (never a reason to report)."""
    results = []
    for it in d.get("c", []):
        if "f" in it:
            st = plugin_list.state(it["f"])
            want = (it.get("s") or "Active").lower()
            if want == "active":
                results.append(st == mobase.PluginState.ACTIVE)
            elif want == "inactive":
                results.append(st == mobase.PluginState.INACTIVE)
            else:
                results.append(st == mobase.PluginState.MISSING)
        elif "flag" in it:
            results.append(False)
        elif "d" in it:
            results.append(_eval_deps(it["d"], plugin_list))
        else:
            results.append(True)
    if not results:
        return True
    return any(results) if (d.get("op") or "").lower() == "or" else all(results)


def _option_applies(opt, plugin_list):
    """Would this patch option be right for the load order as it is now?"""
    if not opt.get("e"):
        return False
    # every master it needs from outside its own archive must be active,
    # or installing it would crash the game
    for m in opt.get("m", []):
        if plugin_list.state(m) != mobase.PluginState.ACTIVE:
            return False
    if opt.get("c"):
        # the FOMOD author's own rule: the first matching pattern decides
        for p in opt.get("p", []):
            if _eval_deps(p["d"], plugin_list):
                return p["t"].lower() in ("recommended", "required")
        return False
    # no rule from the author: needs a master of its own (not the shared one)
    return bool(opt.get("ev"))


def _option_installed(opt, plugin_list):
    return any(plugin_list.state(e) != mobase.PluginState.MISSING for e in opt.get("e", []))


# --------------------------------------------------------------------------
# the plugin
# --------------------------------------------------------------------------
class FomodPatchAutoTick(mobase.IPluginInstallerSimple, mobase.IPluginDiagnose):
    def __init__(self):
        mobase.IPluginInstallerSimple.__init__(self)
        mobase.IPluginDiagnose.__init__(self)
        self._organizer = None
        self._timer = None
        self._recheck_timer = None
        self._problems = []
        self._archive = ""
        self._reinstall_dir = ""
        self._pending_reinstall_dir = ""
        self._reset()

    # ---- IPlugin ---------------------------------------------------------
    def init(self, organizer):
        self._organizer = organizer
        self._open_log()
        self._timer = QTimer()
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._poll)

        # patch watcher: check again after every change, a moment later so
        # that several changes in a row are checked once
        self._recheck_timer = QTimer()
        self._recheck_timer.setSingleShot(True)
        self._recheck_timer.setInterval(1500)
        self._recheck_timer.timeout.connect(self._recheck)
        organizer.onUserInterfaceInitialized(lambda _w: self._schedule_recheck())
        organizer.onProfileChanged(lambda _a, _b: self._schedule_recheck())
        ml = organizer.modList()
        ml.onModInstalled(lambda _m: self._schedule_recheck())
        ml.onModRemoved(lambda _n: self._schedule_recheck())
        ml.onModStateChanged(lambda _s: self._schedule_recheck())
        pl = organizer.pluginList()
        pl.onRefreshed(self._schedule_recheck)
        pl.onPluginStateChanged(lambda _s: self._schedule_recheck())
        organizer.onPluginSettingChanged(self._setting_changed)
        return True

    def _setting_changed(self, plugin, key, _old, _new):
        if plugin == self.name():
            log.info("setting '%s' changed", key)
            self._schedule_recheck()

    def name(self):
        return "FOMOD Patch Auto-Tick"

    def localizedName(self):
        return "FOMOD Patch Auto-Tick"

    def author(self):
        return "tonycubed2"

    def description(self):
        return ("Ticks FOMOD patch options automatically when the mods they "
                "patch are active, and lists patches in mods you already "
                "installed that you can use now.")

    def version(self):
        return mobase.VersionInfo(5, 0, 0, mobase.ReleaseType.FINAL)

    # On/off switches, shown in MO2: Settings > Plugins > FOMOD Patch Auto-Tick
    SETTINGS = (
        ("auto_tick", "Tick (and in pick-one groups select) patches for mods you have, "
                      "while a FOMOD installer is open", True),
        ("auto_untick", "Untick patches that are ticked by default but need a mod you "
                        "do not have (prevents missing-master crashes)", True),
        ("retick_on_reinstall", "When a mod is reinstalled, tick again the options it "
                                "installed last time", True),
        ("patch_watcher", "Patch Watcher: list patches in mods you already installed that "
                          "fit your load order now, in MO2's Notifications", True),
    )

    def settings(self):
        return [mobase.PluginSetting(k, d, v) for k, d, v in self.SETTINGS]

    def _on(self, key):
        try:
            v = self._organizer.pluginSetting(self.name(), key)
        except Exception:
            v = None
        if v is None:
            return dict((k, d) for k, _t, d in self.SETTINGS)[key]
        if isinstance(v, str):
            return v.strip().lower() not in ("false", "0", "no", "")
        return bool(v)

    def _open_log(self):
        # Own log file in MO2's plugins folder (fresh each time MO2 starts), so
        # what the plugin did can be checked without digging for MO2's log.
        # (MO2 runs single-file plugins without __file__, so use MO2's folder.)
        try:
            path = os.path.join(QCoreApplication.applicationDirPath(), "plugins",
                                "FomodPatchAutoTick.log")
            for h in list(log.handlers):
                log.removeHandler(h)
            fh = logging.FileHandler(path, mode="w", encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                              "%H:%M:%S"))
            log.addHandler(fh)
            log.setLevel(logging.INFO)
            log.info("FOMOD Patch Auto-Tick %s loaded", "5")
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
        self._archive = str(archive or "")
        # MO2's own "Reinstall mod", or our Fix button: tick again what that
        # mod has installed now
        self._reinstall_dir = self._pending_reinstall_dir
        self._pending_reinstall_dir = ""
        if reinstallation and current_mod is not None:
            try:
                self._reinstall_dir = current_mod.absolutePath()
            except Exception:
                pass

    def onInstallationEnd(self, result, new_mod):
        try:
            if (result == mobase.InstallResult.SUCCESS and new_mod is not None
                    and self._record):
                self._record["archive"] = self._archive
                new_mod.setPluginSetting(self.name(), RECORD_KEY, json.dumps(self._record))
                log.info("remembered %d patch options of '%s'",
                         len(self._record["options"]), new_mod.name())
        except Exception:
            log.exception("could not remember the FOMOD of the new mod")
        self._stop()
        self._archive = ""
        self._reinstall_dir = ""
        self._schedule_recheck()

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
        self._previous = set()
        self._applied = set()
        self._record = None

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
                # the installer deletes its window when it closes; keep the
                # record until onInstallationEnd saves it
                if sip.isdeleted(self._dialog) or not self._dialog.isVisible():
                    if self._timer is not None:
                        self._timer.stop()
                    self._dialog = None
                    self._stack = None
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
        self._previous = set()
        manager = self._manager()
        cfg_entry = self._fomod_dir.find("ModuleConfig.xml", mobase.FileTreeEntry.FILE)
        cfg_path = manager.extractFile(cfg_entry, True)
        if not cfg_path:
            log.warning("could not extract ModuleConfig.xml")
            return
        root = _parse_xml(cfg_path)
        data_root = self._fomod_dir.parent()

        # options: (step, group, option) -> files, group type, author's rules
        options = {}
        steps = _child(root, "installsteps")
        for step in (_children(steps, "installstep") if steps is not None else []):
            sname = _norm(_attr(step, "name"))
            groups = _child(step, "optionalfilegroups")
            for group in (_children(groups, "group") if groups is not None else []):
                gname = _norm(_attr(group, "name"))
                gtype = _norm(_attr(group, "type"))
                plugins = _child(group, "plugins")
                for plug in (_children(plugins, "plugin") if plugins is not None else []):
                    pname = _norm(_attr(plug, "name"))
                    key = (sname, gname, pname)
                    opt = options.setdefault(key, {"files": [], "conditional": False,
                                                   "patterns": [], "gtype": gtype})
                    # The FOMOD author already decides this option from the
                    # load order (typeDescriptor > dependencyType with patterns):
                    # leave it to the author's own check.
                    td = _child(plug, "typedescriptor")
                    dt = _child(td, "dependencytype") if td is not None else None
                    if dt is not None:
                        opt["conditional"] = True
                        pats = _child(dt, "patterns")
                        for pat in (_children(pats, "pattern") if pats is not None else []):
                            deps = _child(pat, "dependencies")
                            typ = _child(pat, "type")
                            if deps is not None and typ is not None:
                                opt["patterns"].append({"t": _attr(typ, "name"),
                                                        "d": _ser_deps(deps)})
                    files = _child(plug, "files")
                    if files is not None:
                        opt["files"].extend(self._sources(files))

        # which archive plugin files belong to which option. Only the option's
        # own files count: files that conditional installs add from flags
        # depend on choices made on other pages too.
        plugin_list = self._organizer.pluginList()
        opt_plugins = {}
        opt_names = {}
        for key, opt in options.items():
            entries = []
            names = []
            for src in opt["files"]:
                found = self._plugin_entries(data_root, src)
                entries.extend(found)
                kind, _path, dest = src
                for e in found:
                    if kind == "file" and dest and dest.lower().endswith(PLUGIN_EXTS):
                        names.append(os.path.basename(dest.replace("\\", "/")))
                    else:
                        names.append(e.name())
            opt_plugins[key] = entries
            opt_names[key] = names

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

        # what the patch watcher remembers for this mod
        rec_opts = []
        for key, opt in options.items():
            if not opt_names[key]:
                continue
            item = {
                "k": list(key),
                "g": opt["gtype"],
                "e": sorted(set(opt_names[key])),
                "m": sorted(per_option[key].values()),
                "ev": bool([ml for ml in per_option[key] if ml not in shared]),
                "c": opt["conditional"],
                "p": opt["patterns"],
            }
            # patches that were already right at install time and not chosen
            # were skipped on purpose: the watcher does not report them
            item["ai"] = _option_applies(item, plugin_list)
            rec_opts.append(item)
        self._record = {"v": 1, "options": rec_opts}

        # reinstall: tick again the options whose plugin files that mod has now
        if self._reinstall_dir and os.path.isdir(self._reinstall_dir):
            try:
                have = {n.lower() for n in os.listdir(self._reinstall_dir)}
            except OSError:
                have = set()
            for item in rec_opts:
                if all(e.lower() in have for e in item["e"]):
                    self._previous.add(tuple(item["k"]))
            log.info("reinstall: %d options were installed last time", len(self._previous))

    def _sources(self, files_el):
        out = []
        for f in files_el:
            t = _tag(f)
            if t in ("file", "folder"):
                src = _attr(f, "source")
                if src:
                    out.append((t, src.replace("/", "\\").strip("\\"),
                                _attr(f, "destination")))
        return out

    def _plugin_entries(self, data_root, src):
        _kind, path, _dest = src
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

    # ---- ticking -------------------------------------------------------------
    def _apply(self):
        try:
            if self._stack is None or sip.isdeleted(self._stack):
                return
            page = self._stack.currentWidget()
            if not isinstance(page, QGroupBox):
                return
            step = _norm(page.title())
            tick = self._on("auto_tick")
            untick = self._on("auto_untick")
            retick = self._on("retick_on_reinstall")
            for group in page.findChildren(QGroupBox):
                gname = _norm(group.title())
                buttons = [b for b in group.findChildren(QAbstractButton)
                           if self._is_choice(b)]
                radios = []
                for b in buttons:
                    key = (step, gname, _norm(b.text()))
                    if key in self._applied or not b.isEnabled():
                        continue
                    # reinstall: what the mod had installed last time comes first
                    if retick and key in self._previous:
                        self._applied.add(key)
                        if not b.isChecked():
                            b.click()
                            b.setToolTip("Ticked again: installed last time")
                            log.info("ticked again '%s' (installed last time)", key[2])
                        continue
                    dec = self._decisions.get(key)
                    if dec is None:
                        continue
                    ok, outside, missing = dec
                    if isinstance(b, QRadioButton):
                        if ok and tick:
                            radios.append((key, b, outside))
                        continue
                    if isinstance(b, QCheckBox):
                        self._applied.add(key)
                        if ok and tick and not b.isChecked():
                            b.click()
                            b.setToolTip("Auto-ticked: you have " + ", ".join(outside))
                            log.info("auto-ticked '%s' (have %s)", key[2], ", ".join(outside))
                        elif not ok and untick and b.isChecked():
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

    # ---- patch watcher -------------------------------------------------------
    def _schedule_recheck(self, *_args):
        if self._recheck_timer is not None:
            self._recheck_timer.start()

    def _recheck(self):
        try:
            if not self._on("patch_watcher"):
                if self._problems:
                    self._problems = []
                    log.info("patch watcher turned off")
                    self._invalidate()
                return
            ml = self._organizer.modList()
            plist = self._organizer.pluginList()
            found = []
            for mod_name in ml.allMods():
                if not (int(ml.state(mod_name)) & int(mobase.ModState.ACTIVE)):
                    continue
                mod = ml.getMod(mod_name)
                if mod is None:
                    continue
                raw = mod.pluginSetting(self.name(), RECORD_KEY, "")
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                    ignored = set(json.loads(mod.pluginSetting(self.name(), IGNORED_KEY, "[]")
                                             or "[]"))
                except (ValueError, TypeError):
                    continue
                groups = {}
                for opt in rec.get("options", []):
                    groups.setdefault((opt["k"][0], opt["k"][1]), []).append(opt)
                for (step, group), opts in groups.items():
                    one_choice = (opts[0].get("g") or "").lower() in ONE_CHOICE_GROUPS
                    if one_choice and any(_option_installed(o, plist) for o in opts):
                        continue
                    new = [o for o in opts
                           if not o.get("ai")
                           and not _option_installed(o, plist)
                           and _option_applies(o, plist)
                           and "|".join(o["k"]) not in ignored]
                    if one_choice and len(new) != 1:
                        continue  # several alternatives: the player has to choose
                    for o in new:
                        found.append({"mod": mod_name, "key": o["k"],
                                      "masters": o.get("m", []),
                                      "archive": rec.get("archive", "")})
            old = [(p["mod"], p["key"]) for p in self._problems]
            self._problems = found
            if [(p["mod"], p["key"]) for p in found] != old:
                log.info("patch watcher: %d patches you can use now", len(found))
                for p in found:
                    log.info("  %s: %s", p["mod"], p["key"][2])
                self._invalidate()
        except Exception:
            log.exception("patch watcher failed")

    # ---- IPluginDiagnose -------------------------------------------------------
    def activeProblems(self):
        return list(range(len(self._problems)))

    def shortDescription(self, key):
        p = self._problems[key]
        return f"Patch you can use now in {p['mod']}: {p['key'][2]}"

    def fullDescription(self, key):
        p = self._problems[key]
        need = ", ".join(p["masters"]) or "the mod it patches"
        return (f"<b>{p['mod']}</b> has a patch you did not install, and it now fits "
                f"your load order:<br><br>"
                f"<b>{p['key'][2]}</b> (page \"{p['key'][0]}\", group \"{p['key'][1]}\")<br>"
                f"It needs {need} - all active now.<br><br>"
                f"Click <b>Fix</b> to reinstall {p['mod']}: the options you installed "
                f"last time and this patch are ticked for you; choose <b>Replace</b> "
                f"when MO2 asks. Or ignore this patch so it is not listed again.")

    def hasGuidedFix(self, key):
        return True

    def startGuidedFix(self, key):
        try:
            p = self._problems[key]
        except IndexError:
            return
        box = QMessageBox(QApplication.activeWindow())
        box.setWindowTitle("FOMOD Patch Auto-Tick")
        box.setText(f"{p['mod']} has a patch you can use now:\n\n{p['key'][2]}")
        reinstall = box.addButton(f"Reinstall {p['mod']}", QMessageBox.ButtonRole.AcceptRole)
        ignore = box.addButton("Ignore this patch", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        mod = self._organizer.modList().getMod(p["mod"])
        if mod is None:
            return
        if clicked == ignore:
            try:
                ignored = json.loads(mod.pluginSetting(self.name(), IGNORED_KEY, "[]") or "[]")
            except (ValueError, TypeError):
                ignored = []
            ignored.append("|".join(p["key"]))
            mod.setPluginSetting(self.name(), IGNORED_KEY, json.dumps(sorted(set(ignored))))
            log.info("ignored '%s' in %s", p["key"][2], p["mod"])
            self._recheck()
        elif clicked == reinstall:
            archive = self._find_archive(mod, p["archive"])
            if not archive:
                QMessageBox.warning(QApplication.activeWindow(), "FOMOD Patch Auto-Tick",
                                    f"The archive {p['mod']} was installed from is no longer "
                                    f"in your downloads.\n\nDownload {p['mod']} again, then "
                                    f"install it over the old one and tick:\n{p['key'][2]}")
                return
            self._pending_reinstall_dir = mod.absolutePath()
            mod_name = p["mod"]
            QTimer.singleShot(0, lambda: self._organizer.installMod(archive, mod_name))

    def _find_archive(self, mod, stored):
        if stored and os.path.isfile(stored):
            return stored
        try:
            name = mod.installationFile()
        except Exception:
            name = ""
        if name:
            if os.path.isfile(name):
                return name
            path = os.path.join(self._organizer.downloadsPath(), name)
            if os.path.isfile(path):
                return path
        return ""


def createPlugin():
    return FomodPatchAutoTick()
