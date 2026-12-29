# Resolve Matte Baker

[中文使用说明](README.zh-CN.md) · [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)

Two macOS scripts for turning masks and depth maps into reusable grayscale clips in DaVinci Resolve Studio. The scripts use Resolve's built-in tools and local FFmpeg. The prompts and logs are in Chinese.

> **Experimental · offline tests only.** The scripts target the Resolve Studio 20.2.2 scripting API. Live rendering, matte attachment and playback performance have yet to be verified in Resolve. Start with a disposable project.

## Choose a script

- **BakeMatte** takes the Color page Alpha Output of the shot under the playhead. Use it for a tracked Magic Mask, an adjusted Depth Map or a combined key. It extracts the rendered alpha, pads unused source frames with black and registers a new external matte against the original Media Pool clip.
- **DepthBatch** takes selected Media Pool clips. It builds a temporary Fusion Depth Map composition per source, renders the whole clip and registers the result as an external matte. It skips matching outputs that are already attached.

Both scripts leave the original grade in place. You connect the external matte and decide when to turn off the expensive effect. Attaching a file alone does not reduce the work done by the original nodes.

## Install

Use macOS, Resolve Studio with Python 3 scripting, and local `ffmpeg` and `ffprobe` executables. The scripts check `~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin` and the application's PATH.

1. Keep `Install.command`, `BakeMatte.py` and `DepthBatch.py` together. BakeMatte imports helpers from DepthBatch.
2. Run `zsh Install.command` from this directory or double-click the installer in Finder. It copies both scripts to the current user's Resolve Utility scripts folder and refuses to overwrite a different version.
3. Restart Resolve Studio and open **Workspace → Scripts**.

## Bake a mask

1. Isolate the video track and park the playhead on the shot. Finish tracking Magic Mask first. For Depth Map, turn off **Depth Map Preview** and enable **Use OFX Alpha** if the effect is on a corrector node.
2. In the Color node editor, add **Alpha Output** and connect the desired blue key output. Remember any original transparency connections.
3. Run **BakeMatte**, check the shot and give the matte a name. Keep the project and timeline active during the render.
4. Restore the original Alpha Output wiring. Right-click a corrector, choose **Add Matte**, and feed the external matte's luma into the correction's key input. Check motion, inversion and soft edges at the head, middle and tail before disabling the old mask.

For full-source depth maps, select clips in the Media Pool and run **DepthBatch** instead. Use **Add Matte** to connect the resulting clip mattes.

## Limits and project changes

- Start with constant-rate, square-pixel, normal-speed, untransformed footage. BakeMatte expects matching timeline and source frame rates and aspect ratios. Avoid overlapping clips, transitions, stabilization, retiming and complex sizing. Some incompatible edits cannot be detected.
- BakeMatte only covers the current cut. Extending an edit beyond that interval exposes black padding. Long source files can take considerable time and space even for short cuts.
- The scripts add Media Pool references and temporarily change delivery settings. Review the delivery range and destination afterward. A failed run can leave temporary jobs, presets, timelines or files. Live Save may persist project changes.
- Keep the outputs under `~/Movies/Resolve Depth/` available while grading. The logs can include local file names and paths. Remove private details before sharing diagnostics.
- Uninstall by removing the two Python scripts from `~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility/`. This leaves the renders and project links intact.

## Offline tests

Run `python3 -B -m unittest -v test_offline test_bake` on macOS with FFmpeg installed. Tests use synthetic ProRes clips, simulated Resolve objects and a temporary home for the installer. They do not launch Resolve or run its AI models.

## License

This project is source-available under [MIT + NO CLAUDE (MITNC-1.0)](LICENSE). Section 2 excludes Anthropic, PBC and the other parties defined there. Other users may use, modify, distribute and sell the work subject to the license terms. Keep the license notice and preserve the exclusion when redistributing the work or derivatives. Section 2(c) covers independent users’ choice of tools.
