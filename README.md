# EaseTookit

EaseTookit is a small Windows-focused toolkit that collects several practical desktop utilities written in Python. It is designed for everyday file management, quick screen capture workflows, and lightweight input control without requiring a large application framework around every tool.

## Included Tools

### `copy_folder.py`

Creates folder mirror backups with snapshot history. The tool first builds a hard-link based snapshot under a `repository` folder next to the destination, then mirrors the latest source content into the final destination folder with `robocopy`. It supports multiple source/destination pairs, keeps structured manifests and logs, and includes special handling for cloud placeholder directories.

Example:

```powershell
python copy_folder.py "D:\source\folder" "D:\backup\folder"
```

### `screen_select.py`

Provides a fast screen selection workflow. Drag to select an area of the screen, then keep the selected image in a floating preview window. The preview includes quick actions such as copying the image to the clipboard or closing the preview.

### `new_file_editor.py`

Adds a small floating input window for creating a new file in the currently active Windows Explorer folder. Enter a file name, press Enter, and the file is created in that folder. The window closes automatically when the action is complete, Escape is pressed, or the user clicks outside the window.

### `keyboard_lock.py`

Temporarily blocks keyboard input and shows a small top-center unlock button. Clicking the button exits the locked mode. This is useful when the keyboard needs to be disabled briefly while the mouse remains available.

## Requirements

- Windows
- Python 3
- `robocopy`, included with Windows, for `copy_folder.py`
- Pillow for `screen_select.py`
- PyQt6 and pywin32 for `new_file_editor.py`

Install optional dependencies as needed:

```powershell
pip install pillow PyQt6 pywin32
```

## Recommended Hotkey Usage

These tools are most convenient when they are bound to AutoHotkey, PowerToys, keyboard driver macros, or another hotkey/launcher utility. They are designed as small task-focused scripts, so launching them from a shortcut is usually faster than running them manually from a terminal.

- `copy_folder.py`: Best used for repeatable backup or synchronization tasks, such as mirroring important work folders to another disk, keeping a local snapshot history, or updating a prepared backup folder before shutting down.
- `screen_select.py`: Best used as a screenshot hotkey for quick visual notes, temporary image references, UI comparison, or copying a selected screen region directly into chat, documents, or issue reports.
- `new_file_editor.py`: Best used from Windows Explorer when you frequently create files in the current folder, especially for quick notes, source files, config files, or placeholder files without opening a full editor first.
- `keyboard_lock.py`: Best used as a temporary keyboard lock hotkey, such as when cleaning the keyboard, preventing accidental key presses, or keeping keyboard input disabled while still allowing mouse interaction.

## Notes

The tools are independent scripts, so you can run only the utility you need. Because several scripts use Windows APIs directly, they are intended primarily for Windows desktop environments.
