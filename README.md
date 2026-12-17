# androot
Androot is the easier way to root your Android device.

### How To Use

> **Linux only for now.** androot does not unlock your bootloader or patch images for you. It walks you through the flashing steps and refuses to flash when a safety check fails.

**Before you start, you need:**
- `adb` and `fastboot` installed
- udev rules for your device (the app's **Run doctor** button tells you what's missing)
- USB debugging enabled and the bootloader unlocked on your phone
- Your stock `boot` or `init_boot` image, patched in Magisk or KernelSU

**Steps:**
1. Download the AppImage from Releases.
2. Make it executable and run it:
   ```bash
   chmod +x androot-gui-x86_64.AppImage
   ./androot-gui-x86_64.AppImage
   ```
   If it fails with a FUSE error, install `libfuse2` or run it with `--appimage-extract-and-run`.
3. **Device tab:** click **Run doctor**, then **Read device info**.
4. **Images tab:** push your stock image to the phone, patch it in the Magisk or KernelSU app, then pull the patched image back. Then click **Reboot to bootloader**.
5. **Flash tab:** click **Run safety checks**. Use the dry run first to see the exact command, then untick dry run and type the confirmation phrase to flash.
6. Reboot your phone.

## What it does
- Reads your device over ADB and recommends `boot` or `init_boot`
- Pushes the stock image, pulls the patched one
- Refuses to flash unless the bootloader is unlocked, the codename matches,
  the image is valid and (optionally) matches your SHA-256
- Requires you to type a confirmation phrase before any flash; has a dry-run mode

Please install the required tools for this project yourself, and also enable Developer Options on your Android device (to enable USB Debugging and unlocking the bootloader) and also having your own image patched in Magisk. Please search how to do this on a standard search engine, as i'm not willing to add a special section in Androot for this.

This project is programmed in the programming language Python.

---

### Disclaimer

Please use this at your own risk, as unlocking your bootloader and flashing a custom image may void your device's warranty.
This program ("tool") also expects you to know how to unlock a bootloader, flashing your own image and rooting your device.

---

### Building the project yourself

To build this project into the executable for your platform yourself, you will need to use PyInstaller.

**How do I install PyInstaller?**

Install it through these commands:

Windows
``` python -m pip install pyinstaller ```

MacOS / Linux
``` python3 -m pip install pyinstaller ```

After that, download the source of this project (or clone it) and compile it into an executable for your platform. (Linux-only, for now.)

Also needed tools:
- ADB
- tkinter
- Python itself (Python 3.11+)
- fastboot
- udev rules

---

### License 

This program is licensed under the GNU General Public License, which allows you to to copy, inspect, change and redistribute my code, but you will need to credit me, but you will need to redistribute it with the same license, and you aren't allowed to add extra restrictions (like NDAs). I am also not legally responsible for anyone that gets infected by a third-party's modified version of my code. You also need to keep the license text and copyright notices present.
