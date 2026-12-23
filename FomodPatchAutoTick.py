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
import shutil
import struct
import subprocess
import tempfile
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
# where the FOMOD's files come from: the installer's archive tree, or (for the
# scan of mods installed earlier) an archive in the downloads folder
# --------------------------------------------------------------------------
def _sources(files_el):
    out = []
    for f in files_el:
        t = _tag(f)
        if t in ("file", "folder"):
            src = _attr(f, "source")
            if src:
                out.append((t, src.replace("/", "\\").strip("\\"), _attr(f, "destination")))
    return out


class TreeSource:
    """Files of the archive being installed (MO2's IFileTree)."""

    def __init__(self, data_root, manager):
        self.root = data_root
        self.manager = manager
        self._entries = {}

    def _walk(self, tree):
        out, stack = [], [tree]
        while stack:
            t = stack.pop()
            for e in t:
                if e.isDir():
                    stack.append(e)
                else:
                    out.append(e)
        return out

    def plugin_files(self, path):
        """Plugin files a <file>/<folder> source covers: list of (id, name)."""
        entry = self.root.find(path)
        if entry is None:
            return []
        found = [entry] if entry.isFile() else self._walk(entry)
        out = []
        for e in found:
            if e.isFile() and e.name().lower().endswith(PLUGIN_EXTS):
                pid = e.path().lower()
                self._entries[pid] = e
                out.append((pid, e.name()))
        return out

    def own_plugins(self):
        return {e.name().lower() for e in self._walk(self.root)
                if e.isFile() and e.name().lower().endswith(PLUGIN_EXTS)}

    def extract(self, ids):
        ids = list(ids)
        if not ids:
            return {}
        paths = self.manager.extractFiles([self._entries[i] for i in ids], True)
        if len(paths) != len(ids):
            return None
        return dict(zip(ids, paths))


class ArchiveSource:
    """Files of an archive in the downloads folder, read with 7-Zip or tar."""

    def __init__(self, tool, archive, files, prefix, workdir):
        self.tool = tool              # Unpacker
        self.archive = archive
        self.files = files            # lower path -> real path (files only)
        self.prefix = prefix          # folder the fomod folder sits in ("" = root)
        self.workdir = workdir

    def _full(self, path):
        return (self.prefix + "\\" + path) if self.prefix else path

    def plugin_files(self, path):
        full = self._full(path).lower()
        out = []
        if full in self.files:
            names = [full]
        else:
            names = [p for p in self.files if p.startswith(full + "\\")]
        for p in names:
            if p.endswith(PLUGIN_EXTS):
                out.append((p, self.files[p].split("\\")[-1]))
        return out

    def own_plugins(self):
        pre = (self.prefix.lower() + "\\") if self.prefix else ""
        return {real.split("\\")[-1].lower() for p, real in self.files.items()
                if p.startswith(pre) and p.endswith(PLUGIN_EXTS)}

    def extract(self, ids):
        ids = list(ids)
        if not ids:
            return {}
        real = [self.files[i] for i in ids]
        if not self.tool.extract(self.archive, real, self.workdir):
            return None
        out = {}
        for i, r in zip(ids, real):
            p = os.path.join(self.workdir, *r.split("\\"))
            if not os.path.isfile(p):
                return None
            out[i] = p
        return out


def analyze_fomod(root, source, organizer):
    """Read a ModuleConfig.xml: every option, the plugin files it installs and
    the masters those need from outside the archive."""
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
                key = (sname, gname, _norm(_attr(plug, "name")))
                opt = options.setdefault(key, {"files": [], "conditional": False,
                                               "patterns": [], "gtype": gtype})
                # The FOMOD author already decides this option from the load
                # order (typeDescriptor > dependencyType with patterns)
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
                    opt["files"].extend(_sources(files))

    # Only the option's own files count: files that conditional installs add
    # from flags depend on choices made on other pages too.
    opt_ids, opt_names = {}, {}
    for key, opt in options.items():
        ids, names = [], []
        for kind, path, dest in opt["files"]:
            for pid, name in source.plugin_files(path):
                ids.append(pid)
                if kind == "file" and dest and dest.lower().endswith(PLUGIN_EXTS):
                    names.append(os.path.basename(dest.replace("\\", "/")))
                else:
                    names.append(name)
        opt_ids[key], opt_names[key] = ids, names

    all_ids = sorted({i for ids in opt_ids.values() for i in ids})
    paths = source.extract(all_ids)
    if paths is None:
        log.warning("could not extract the patch plugin files")
        return None
    masters_of = {i: _read_masters(p) for i, p in paths.items()}

    own = source.own_plugins()
    game = organizer.managedGame()
    base = set()
    for getter in ("primaryPlugins", "DLCPlugins", "CCPlugins"):
        try:
            base.update(n.lower() for n in getattr(game, getter)())
        except Exception:
            pass

    per_option = {}
    for key, ids in opt_ids.items():
        out = {}
        for i in ids:
            for m in (masters_of.get(i) or []):
                ml = m.lower()
                if ml not in own and ml not in base:
                    out[ml] = m
        per_option[key] = out

    # A patch collection's patches all master the mod they belong to (every
    # Grand Solitude patch masters Grand Solitude's own plugin). That shared
    # master says nothing about which mod a single patch is for, so it is not
    # used as evidence: a master counts only if fewer than half of the options
    # with plugin files need it.
    with_plugins = [k for k, v in per_option.items() if v]
    uses = {}
    for k in with_plugins:
        for ml in per_option[k]:
            uses[ml] = uses.get(ml, 0) + 1
    shared = {ml for ml, n in uses.items() if n >= 2 and n * 2 >= len(with_plugins)}
    if shared:
        log.info("FOMOD: masters shared by most options (not used as evidence): %s",
                 ", ".join(sorted(shared)))
    mod_el = _child(root, "modulename")
    return {"module": _norm(mod_el.text if mod_el is not None else ""),
            "options": options, "per_option": per_option, "shared": shared,
            "names": opt_names}


def make_record(info, plugin_list, mark_fitting):
    """What the patch watcher remembers about one FOMOD."""
    rec_opts = []
    for key, opt in info["options"].items():
        names = info["names"][key]
        if not names:
            continue
        per = info["per_option"][key]
        item = {
            "k": list(key),
            "g": opt["gtype"],
            "e": sorted(set(names)),
            "m": sorted(per.values()),
            "ev": bool([ml for ml in per if ml not in info["shared"]]),
            "c": opt["conditional"],
            "p": opt["patterns"],
        }
        # at install time: a patch that already fitted and was not chosen was
        # skipped on purpose. A scan of a mod installed earlier cannot know
        # that, so it reports those too (the Fix button can ignore them).
        item["ai"] = _option_applies(item, plugin_list) if mark_fitting else False
        rec_opts.append(item)
    return {"v": 1, "options": rec_opts}



# --------------------------------------------------------------------------
# finding mods by name: for options whose files say nothing (no masters),
# e.g. "Do you use Seasons?" for an SKSE mod that has no plugin file
# --------------------------------------------------------------------------
_DECOR = {"patch", "patches", "compatibility", "compat", "support", "supported",
          "version", "esp", "esl", "esm", "plugin", "plugins", "addon", "add", "on",
          "do", "you", "use", "using", "are", "have", "yes", "no", "fix", "fixes",
          "integration", "optional", "official", "files", "file", "install"}
_SMALL = {"the", "a", "an", "and", "of", "for", "with", "by", "in", "to", "mod", "mods",
          "se", "ae", "sse", "le", "vr", "edition", "special", "anniversary", "skse"}
_YES = {"yes", "y", "i do", "yes i do", "enable", "enabled", "install"}
_NO = {"no", "n", "i dont", "i do not", "no i dont", "none", "disable", "disabled", "skip"}


def _words(text):
    text = (text or "").lower().replace("&", " and ").replace("'", "")
    text = re.sub(r"\.(esp|esm|esl|dll)$", "", text.strip())
    # split camel case (po3_SeasonsOfSkyrim) before lowering would be lost,
    # so the caller passes original case to _camel first where needed
    return [w for w in re.split(r"[^a-z0-9]+", text) if w]


def _camel(text):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text or "")


def _content(words):
    return [w for w in words if w not in _DECOR and w not in _SMALL]


def _yes_no(name):
    n = " ".join(_words(name))
    if n in _YES:
        return "yes"
    if n in _NO:
        return "no"
    return None


class InstalledIndex:
    """Names of what is active now: mods (left pane), plugins, SKSE DLLs."""

    def __init__(self, organizer, exclude_words, exclude_names):
        self.items = []  # (label, content words)
        ml = organizer.modList()
        own = set(exclude_words)
        for name in ml.allMods():
            try:
                if not (int(ml.state(name)) & int(mobase.ModState.ACTIVE)):
                    continue
            except Exception:
                continue
            self._add(name, name, own)
        plist = organizer.pluginList()
        try:
            for name in plist.pluginNames():
                if name.lower() in exclude_names:
                    continue
                if plist.state(name) == mobase.PluginState.ACTIVE:
                    self._add(name, name, own)
        except Exception:
            pass
        try:
            for path in organizer.findFiles("SKSE/Plugins", "*.dll"):
                base = os.path.basename(path)
                self._add(base, _camel(os.path.splitext(base)[0]), own)
        except Exception:
            pass

    def _add(self, label, text, own):
        cw = _content(_words(text))
        # skip the mod this FOMOD itself belongs to
        if cw and own and all(w in own for w in cw):
            return
        if cw:
            self.items.append((label, cw))

    def find(self, phrase):
        """Label of an active mod/plugin/DLL that this phrase names, or None."""
        pw = _content(_words(phrase))
        if not pw:
            return None
        for label, cw in self.items:
            if len(pw) == 1:
                if cw == pw:
                    return label
                continue
            # every word of the phrase, in order, in the mod's name
            it = iter(cw)
            if all(any(w == c for c in it) for w in pw):
                return label
        return None


def _option_phrases(key, names, module):
    """Mod names an option is about: its patch files' names (without this
    mod's own name) and, for yes/no questions, the page and question."""
    mod_words = _content(_words(module))
    out = []
    for n in names:
        w = _words(_camel(n))
        # drop the FOMOD's own name from the front ("Freak's Floral Fields- Seasons...")
        cw = _content(w)
        if mod_words and cw[:len(mod_words)] == mod_words:
            cw = cw[len(mod_words):]
        if len(cw) >= 2:
            out.append(" ".join(cw))
    if _yes_no(key[2]):
        for text in (key[0], key[1]):
            cw = _content(_words(text))
            if mod_words and cw[:len(mod_words)] == mod_words:
                cw = cw[len(mod_words):]
            if cw:
                out.append(" ".join(cw))
    else:
        cw = _content(_words(key[2]))
        if len(cw) >= 2:
            out.append(" ".join(cw))
    seen, res = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            res.append(p)
    return res

# --------------------------------------------------------------------------
# reading archives without the installer: 7-Zip, or Windows' own tar
# --------------------------------------------------------------------------
class Unpacker:
    def __init__(self, organizer, plugin_name):
        self.seven = self._find_7zip(organizer, plugin_name)
        self.tar = shutil.which("tar")

    @staticmethod
    def _find_7zip(organizer, plugin_name):
        try:
            custom = organizer.pluginSetting(plugin_name, "seven_zip_path")
        except Exception:
            custom = ""
        cands = [str(custom or "").strip().strip('"')]
        try:
            import winreg
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\7-Zip") as k:
                        cands.append(os.path.join(winreg.QueryValueEx(k, "Path")[0], "7z.exe"))
                except OSError:
                    pass
        except ImportError:
            pass
        for env in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            if os.environ.get(env):
                cands.append(os.path.join(os.environ[env], "7-Zip", "7z.exe"))
        cands.append(shutil.which("7z") or "")
        for c in cands:
            if c and os.path.isfile(c):
                return c
        return ""

    def available(self):
        return bool(self.seven or self.tar)

    @staticmethod
    def _run(args, timeout=600):
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        return subprocess.run(args, capture_output=True, timeout=timeout, **kw)

    def list(self, archive):
        """Files in the archive (paths with backslashes), or None."""
        if self.seven:
            try:
                r = self._run([self.seven, "l", "-slt", "-ba", "-sccUTF-8", archive])
            except Exception:
                r = None
            if r is not None and r.returncode == 0:
                files, path, is_dir = [], None, False
                for line in r.stdout.decode("utf-8", "replace").splitlines() + [""]:
                    if line.startswith("Path = "):
                        path, is_dir = line[7:], False
                    elif line.startswith("Folder = "):
                        is_dir = line[9:].strip() == "+"
                    elif line.startswith("Attributes = ") and "D" in line[13:].split(" ")[0]:
                        is_dir = True
                    elif not line.strip() and path is not None:
                        if not is_dir:
                            files.append(path.replace("/", "\\"))
                        path = None
                return files
        if self.tar:
            try:
                r = self._run([self.tar, "-tf", archive])
            except Exception:
                return None
            if r.returncode == 0:
                return [p.replace("/", "\\") for p in
                        r.stdout.decode("utf-8", "replace").splitlines()
                        if p and not p.endswith("/")]
        return None

    def extract(self, archive, members, outdir):
        if self.seven:
            listfile = os.path.join(outdir, "_list.txt")
            with open(listfile, "w", encoding="utf-8") as f:
                f.write("\n".join(m.replace("\\", os.sep) for m in members))
            try:
                r = self._run([self.seven, "x", "-y", "-spd", "-scsUTF-8", "-sccUTF-8",
                               "-o" + outdir, archive, "@" + listfile])
                if r.returncode == 0:
                    return True
            except Exception:
                pass
        if self.tar:
            try:
                r = self._run([self.tar, "-xf", archive, "-C", outdir]
                              + [m.replace("\\", "/") for m in members])
                return r.returncode == 0
            except Exception:
                return False
        return False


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
        return mobase.VersionInfo(10, 0, 0, mobase.ReleaseType.FINAL)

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
        ("seven_zip_path", "Scan of mods installed earlier: full path to 7z.exe, only if "
                           "7-Zip is not found by itself (leave empty)", ""),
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
            log.info("FOMOD Patch Auto-Tick %s loaded", "10")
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
        self._by_name = {}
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
        info = analyze_fomod(root, TreeSource(self._fomod_dir.parent(), manager),
                             self._organizer)
        if info is None:
            return
        options, per_option, shared = info["options"], info["per_option"], info["shared"]
        plugin_list = self._organizer.pluginList()

        skipped = 0
        for key, opt in options.items():
            if opt["conditional"]:
                skipped += 1
                continue
            outside = {m for ml, m in per_option[key].items() if ml not in shared}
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

        # what the patch watcher remembers for this mod; patches that were
        # already right at install time and not chosen were skipped on purpose
        self._record = make_record(info, plugin_list, mark_fitting=True)

        # Options the FOMOD author decides from the load order: when the
        # author's own rule says "recommended" now (the mod it is for is
        # active) and all its masters are active, treat it like a patch we
        # found ourselves, so a reinstall from the Fix button selects it even
        # where another choice was picked last time.
        for item in self._record["options"]:
            key = tuple(item["k"])
            if item["c"] and key not in self._decisions and _option_applies(item, plugin_list):
                need = [m for m in item["m"] if m.lower() not in shared] or list(item["m"])
                self._decisions[key] = (True, need or ["the mod it is for"], [])

        # Options nothing above decided, whose files name no mod they need
        # (no masters): look for the mod by name among your active mods,
        # plugins and SKSE DLLs. "Do you use Seasons?" -> Seasons of Skyrim.
        self._by_name = {}
        try:
            own_names = {n.lower() for ns in info["names"].values() for n in ns}
            index = InstalledIndex(self._organizer, _content(_words(info["module"])), own_names)
            groups = {}
            for key in options:
                groups.setdefault((key[0], key[1]), []).append(key)
            for keys in groups.values():
                if any(k in self._decisions for k in keys):
                    continue
                one_choice = (options[keys[0]]["gtype"] or "").lower() in ONE_CHOICE_GROUPS
                yn = {(_yes_no(k[2]) or ""): k for k in keys}
                about_mod = re.search(r"\b(use|using|have|has|installed?|running)\b", keys[0][1].lower()) or \
                    re.search(r"\b(compat\w*|patch\w*|support\w*|integration)\b", keys[0][0].lower())
                if one_choice and len(keys) == 2 and "yes" in yn and "no" in yn:
                    if not about_mod:
                        continue  # a feature question ("Do you want dirt cliff grass?")
                    phrases = _option_phrases(yn["yes"], info["names"][yn["yes"]], info["module"])
                    hit = next(((p, index.find(p)) for p in phrases if index.find(p)), None)
                    if hit:
                        self._by_name[yn["yes"]] = (True, f"you have {hit[1]}")
                    elif any(len(p.split()) >= 2 for p in phrases):
                        strong = [p for p in phrases if len(p.split()) >= 2]
                        self._by_name[yn["no"]] = (True, "not found in your mods: " + strong[0])
                    continue
                for k in keys:
                    for p in _option_phrases(k, info["names"][k], info["module"]):
                        label = index.find(p)
                        if label:
                            self._by_name[k] = (True, f"you have {label}")
                            break
            for k, (_ok, why) in sorted(self._by_name.items()):
                log.info("  [by name] %s / %s / %s  (%s)", k[0], k[1], k[2], why)
        except Exception:
            log.exception("finding mods by name failed")

        # reinstall: tick again the options whose own plugin files that mod has
        # now. A plugin that several options install (the mod's main plugin)
        # says nothing about which of them was chosen, so only plugins that
        # belong to one option count.
        if self._reinstall_dir and os.path.isdir(self._reinstall_dir):
            try:
                have = {n.lower() for n in os.listdir(self._reinstall_dir)}
            except OSError:
                have = set()
            names = info["names"]
            uses = {}
            for key in options:
                for e in set(n.lower() for n in names[key]):
                    uses[e] = uses.get(e, 0) + 1

            def status(key):
                own_files = {n.lower() for n in names[key] if uses[n.lower()] == 1}
                if not own_files:
                    return "unknown"
                if all(e in have for e in own_files):
                    return "present"
                if not any(e in have for e in own_files):
                    return "absent"
                return "unknown"

            groups = {}
            for key in options:
                groups.setdefault((key[0], key[1]), []).append(key)
            for gkey, keys in groups.items():
                st = {k: status(k) for k in keys}
                present = [k for k in keys if st[k] == "present"]
                self._previous.update(present)
                # pick-one group where the chosen option installs no plugin of
                # its own (e.g. "No"): every other choice's own plugin is
                # missing from the mod, so the one left was chosen
                one_choice = (options[keys[0]]["gtype"] or "").lower() in ONE_CHOICE_GROUPS
                if one_choice and not present:
                    unknown = [k for k in keys if st[k] == "unknown"]
                    absent = [k for k in keys if st[k] == "absent"]
                    if len(unknown) == 1 and absent:
                        self._previous.add(unknown[0])
            log.info("reinstall: %d options were installed last time", len(self._previous))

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
                buttons = []
                for b in group.findChildren(QAbstractButton):
                    if not self._is_choice(b) or not b.isEnabled():
                        continue
                    key = (step, gname, _norm(b.text()))
                    if key in self._applied:
                        continue
                    self._applied.add(key)
                    buttons.append((key, b, self._decisions.get(key), key in self._previous))
                named = {x[0]: self._by_name.get(x[0]) for x in buttons}

                # pick-one group: a patch that fits now wins over what was
                # chosen last time (that is what the Fix reinstall is for)
                radios = [x for x in buttons if isinstance(x[1], QRadioButton)]
                fitting = [x for x in radios if x[2] is not None and x[2][0]]
                if tick and len(fitting) == 1:
                    key, b, dec, _prev = fitting[0]
                    if not b.isChecked():
                        b.click()
                        b.setToolTip("Auto-selected: you have " + ", ".join(dec[1]))
                        log.info("auto-selected '%s' (have %s)", key[2], ", ".join(dec[1]))
                elif tick and not fitting and \
                        len([x for x in radios if named.get(x[0])]) == 1 and \
                        (not any(x[3] for x in radios) or
                         "you have" in named[[x for x in radios if named.get(x[0])][0][0]][1]):
                    # found by name: a mod you have now wins over last time's
                    # choice; "not found" only decides when there is no
                    # earlier choice to bring back
                    key, b, _dec, _prev = [x for x in radios if named.get(x[0])][0]
                    if not b.isChecked():
                        b.click()
                        b.setToolTip("Auto-selected: " + named[key][1])
                        log.info("auto-selected '%s' (%s)", key[2], named[key][1])
                elif retick:
                    prev = [x for x in radios if x[3]]
                    if len(prev) == 1 and not prev[0][1].isChecked():
                        prev[0][1].click()
                        prev[0][1].setToolTip("Selected again: installed last time")
                        log.info("selected again '%s' (installed last time)", prev[0][0][2])

                for key, b, dec, prev in buttons:
                    if not isinstance(b, QCheckBox):
                        continue
                    if dec is not None and dec[0]:
                        if tick and not b.isChecked():
                            b.click()
                            b.setToolTip("Auto-ticked: you have " + ", ".join(dec[1]))
                            log.info("auto-ticked '%s' (have %s)", key[2], ", ".join(dec[1]))
                    elif dec is not None:
                        # a mod it needs is missing: never tick it, even if it
                        # was installed last time (missing-master crash)
                        if untick and b.isChecked():
                            b.click()
                            b.setToolTip("Auto-unticked: missing " + ", ".join(dec[2]))
                            log.info("auto-unticked '%s' (missing %s)", key[2], ", ".join(dec[2]))
                    elif named.get(key) and tick and not b.isChecked():
                        b.click()
                        b.setToolTip("Auto-ticked: " + named[key][1])
                        log.info("auto-ticked '%s' (%s)", key[2], named[key][1])
                    elif prev and retick and not b.isChecked():
                        b.click()
                        b.setToolTip("Ticked again: installed last time")
                        log.info("ticked again '%s' (installed last time)", key[2])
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
                # files in the mod folder count as installed even before MO2
                # has refreshed its plugin list (right after a reinstall)
                try:
                    in_folder = {f.lower() for f in os.listdir(mod.absolutePath())}
                except OSError:
                    in_folder = set()

                def installed(o):
                    return _option_installed(o, plist) or \
                        any(e.lower() in in_folder for e in o.get("e", []))
                groups = {}
                for opt in rec.get("options", []):
                    groups.setdefault((opt["k"][0], opt["k"][1]), []).append(opt)
                for (step, group), opts in groups.items():
                    one_choice = (opts[0].get("g") or "").lower() in ONE_CHOICE_GROUPS
                    if one_choice and any(installed(o) for o in opts):
                        continue
                    new = [o for o in opts
                           if not o.get("ai")
                           and not installed(o)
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
        ignore_all = box.addButton(f"Ignore all patches of {p['mod']}",
                                   QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        mod = self._organizer.modList().getMod(p["mod"])
        if mod is None:
            return
        if clicked in (ignore, ignore_all):
            try:
                ignored = json.loads(mod.pluginSetting(self.name(), IGNORED_KEY, "[]") or "[]")
            except (ValueError, TypeError):
                ignored = []
            if clicked == ignore_all:
                ignored.extend("|".join(q["key"]) for q in self._problems
                               if q["mod"] == p["mod"])
            else:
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
            # run the reinstall now, not later: MO2 refreshes the Notifications
            # list the moment this returns, so the list must already be up to date
            try:
                self._organizer.installMod(archive, mod_name)
            except Exception:
                log.exception("reinstall failed")
            self._recheck()

    # ---- scan of mods installed before the watcher existed ------------------
    def scan_all(self, parent=None):
        """Read the FOMOD of every active mod that the watcher does not know yet,
        from that mod's archive in the downloads folder."""
        from PyQt6.QtWidgets import QProgressDialog
        unpacker = Unpacker(self._organizer, self.name())
        if not unpacker.available():
            QMessageBox.warning(parent, "FOMOD Patch Auto-Tick",
                                "The scan needs 7-Zip to read the archives in your "
                                "downloads, and it was not found.\n\nInstall 7-Zip "
                                "(free, 7-zip.org), or put the path to 7z.exe in Settings > "
                                "Plugins > FOMOD Patch Auto-Tick > seven_zip_path.")
            return
        ml = self._organizer.modList()
        plist = self._organizer.pluginList()
        todo = []
        for name in ml.allMods():
            if not (int(ml.state(name)) & int(mobase.ModState.ACTIVE)):
                continue
            mod = ml.getMod(name)
            if mod is None or mod.isSeparator() or mod.isForeign() or mod.isOverwrite():
                continue
            todo.append((name, mod))

        prog = QProgressDialog("Checking your mods' FOMODs...", "Stop", 0, len(todo), parent)
        prog.setWindowTitle("FOMOD Patch Auto-Tick")
        prog.setMinimumDuration(0)
        counts = {"new": 0, "known": 0, "no_fomod": 0, "no_archive": 0, "unreadable": 0}
        no_archive = []
        for n, (name, mod) in enumerate(todo):
            prog.setValue(n)
            prog.setLabelText(f"Checking {name}  ({n + 1} of {len(todo)})")
            QApplication.processEvents()
            if prog.wasCanceled():
                break
            archive = self._find_archive(mod, "")
            raw = mod.pluginSetting(self.name(), RECORD_KEY, "")
            if raw:
                try:
                    old = json.loads(raw)
                except ValueError:
                    old = {}
                # known already (installed with the watcher, or scanned from
                # this same archive)
                if old.get("options") or old.get("archive") == archive:
                    counts["known"] += 1
                    continue
            if not archive:
                if mod.installationFile():
                    counts["no_archive"] += 1
                    no_archive.append(name)
                continue
            try:
                rec = self._scan_archive(unpacker, archive)
            except Exception:
                log.exception("scan of %s failed", archive)
                rec = None
            if rec is None:
                counts["unreadable"] += 1
                continue
            rec["archive"] = archive
            mod.setPluginSetting(self.name(), RECORD_KEY, json.dumps(rec))
            if rec.get("options"):
                counts["new"] += 1
                log.info("scan: remembered %d patch options of '%s'", len(rec["options"]), name)
            else:
                counts["no_fomod"] += 1
        prog.setValue(len(todo))
        self._recheck()
        found = len(self._problems)
        msg = (f"Checked {len(todo)} active mods.\n\n"
               f"FOMODs read now: {counts['new']}\n"
               f"Already known: {counts['known']}\n"
               f"No FOMOD with patches: {counts['no_fomod']}\n"
               f"Archive no longer in downloads: {counts['no_archive']}\n"
               f"Archive could not be read: {counts['unreadable']}\n\n"
               f"Patches you can use now: {found}")
        if found:
            msg += "\n\nSee MO2's Notifications (the yellow warning icon) - each has a Fix button."
        log.info("scan done: %s", msg.replace("\n", " | "))
        if no_archive:
            log.info("scan: archive missing for: %s", ", ".join(no_archive))
        QMessageBox.information(parent, "FOMOD Patch Auto-Tick", msg)

    def _scan_archive(self, unpacker, archive):
        files = unpacker.list(archive)
        if files is None:
            return None
        lower = {f.lower(): f for f in files}
        cfg = [f for f in lower if f == "fomod\\moduleconfig.xml"
               or f.endswith("\\fomod\\moduleconfig.xml")]
        if not cfg:
            return {"v": 1, "options": []}
        cfg = min(cfg, key=len)
        if cfg == "fomod\\moduleconfig.xml":
            prefix = ""
        else:
            prefix = lower[cfg][:-len("\\fomod\\moduleconfig.xml")]
        work = tempfile.mkdtemp(prefix="FomodPatchAutoTick_")
        try:
            if not unpacker.extract(archive, [lower[cfg]], work):
                return None
            root = _parse_xml(os.path.join(work, *lower[cfg].split("\\")))
            info = analyze_fomod(root, ArchiveSource(unpacker, archive, lower, prefix, work),
                                 self._organizer)
            if info is None:
                return None
            return make_record(info, self._organizer.pluginList(), mark_fitting=False)
        finally:
            shutil.rmtree(work, ignore_errors=True)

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


class FomodPatchScanTool(mobase.IPluginTool):
    """Tools menu entry: scan mods installed before the Patch Watcher existed."""

    def __init__(self, main):
        mobase.IPluginTool.__init__(self)
        self._main = main
        self._organizer = None

    def init(self, organizer):
        self._organizer = organizer
        return True

    def name(self):
        return "FOMOD Patch Auto-Tick Scan"

    def localizedName(self):
        return "FOMOD Patch Auto-Tick Scan"

    def author(self):
        return "tonycubed2"

    def description(self):
        return ("Reads the FOMOD of every active mod installed before FOMOD Patch "
                "Auto-Tick 4, from its archive in your downloads, so the Patch Watcher "
                "also covers them.")

    def version(self):
        return mobase.VersionInfo(10, 0, 0, mobase.ReleaseType.FINAL)

    def settings(self):
        return []

    def displayName(self):
        return "FOMOD Patch Auto-Tick: Scan all mods for missed patches"

    def tooltip(self):
        return ("Check the FOMODs of all your active mods - also the ones installed "
                "before this plugin - for patches you can use now")

    def icon(self):
        from PyQt6.QtGui import QIcon
        return QIcon()

    def display(self):
        self._main.scan_all(self._parentWidget())


def createPlugins():
    main = FomodPatchAutoTick()
    return [main, FomodPatchScanTool(main)]
