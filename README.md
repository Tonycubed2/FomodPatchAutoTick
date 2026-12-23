# FOMOD Patch Auto-Tick

A Mod Organizer 2 plugin that ticks FOMOD patch options for you.

When a FOMOD installer shows a page of patch options, it is easy to miss one. You have to know which of your hundreds of mods each patch is for. This plugin checks that for you.

## What it does

For each option on a FOMOD page, the plugin reads the plugin files (.esp / .esm / .esl) that option would install and looks at their masters.

- If every master that comes from another mod is **active** in your load order, the box gets ticked.
- In a "pick one" group, the one choice whose mods you have gets selected.
- If a patch is ticked by default but the mod it patches is **not** active, it gets unticked. Installing it would cause a missing-master crash.
- Hover over a box it changed to see why (for example "Auto-ticked: you have Unofficial Skyrim Special Edition Patch.esp").
- If you change a box yourself, the plugin leaves it alone, even when you go back and forth between pages.

Everything it does is written to `FomodPatchAutoTick.log` in MO2's plugins folder.

## Patch Watcher (from version 4)

The plugin remembers the patch options of every FOMOD you install (saved in that mod's meta.ini). Each time you install, remove, enable or disable a mod or plugin, it checks them all again. Patches that now fit your load order, and that you did not install, are listed in MO2's Notifications (the yellow warning icon in the toolbar). The Fix button reinstalls the mod from your downloads with your old options and the new patch ticked, or ignores the patch.

- Mods installed before version 4: run Tools > "FOMOD Patch Auto-Tick: Scan all mods for missed patches" (version 6). It reads each active mod's FOMOD from its archive in your downloads with 7-Zip.
- Patches that already fitted at install time and were not chosen are not reported.
- The Fix needs the mod's archive still in MO2's downloads.

## On/off switches (from version 5)

In MO2: Settings > Plugins > FOMOD Patch Auto-Tick. Each part can be switched off on its own (all are on by default):

- `auto_tick` - tick patches for mods you have while a FOMOD installer is open
- `auto_untick` - untick default-ticked patches that need a mod you do not have
- `retick_on_reinstall` - tick again the options a mod installed last time when you reinstall it
- `patch_watcher` - list patches you can use now in MO2's Notifications
- `seven_zip_path` - path to 7z.exe for the scan, only if 7-Zip is not found by itself

## What it does not do

- Options the FOMOD already checks against your load order are left to the FOMOD's own rules.
- A master that most options share (in a patch collection, the mod the collection belongs to) is not counted as proof that you have the patched mod.

- Options that install no plugin file (only meshes, textures, scripts or ini files) are left alone. They have no masters to check.
- It works with MO2's own FOMOD installer and with FOMOD Plus. It does not change how anything gets installed; it only sets the boxes. You can still change any box before you press Install.

## Requirements

- Mod Organizer 2.5.x (Python plugin support, which comes with MO2)
- Works with MO2's own FOMOD installer or with FOMOD Plus

## Installation

1. Close Mod Organizer 2.
2. Copy `FomodPatchAutoTick.py` into the `plugins` folder inside your MO2 folder.
3. Start Mod Organizer 2.

To turn it off: Settings, Plugins tab, FOMOD Patch Auto-Tick, untick "enabled".

## Author

tonycubed2
