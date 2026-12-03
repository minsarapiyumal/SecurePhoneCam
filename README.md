# SecurePhoneCam (Windows Standalone Edition)

A **standalone, zero-cloud, encrypted** phone-to-laptop virtual webcam for Windows 10/11 — **no OBS Studio or third-party virtual camera software required**.

## Download & Install (Windows 10/11)

1. **[Download SecurePhoneCam-Setup.exe (Latest Release)](https://github.com/minsarapiyumal/SecurePhoneCam/releases/latest/download/SecurePhoneCam-Setup.exe)** *(or browse all versions on the [Releases page](https://github.com/minsarapiyumal/SecurePhoneCam/releases/latest))*.
2. Run `SecurePhoneCam-Setup.exe` to install the app and register the virtual camera driver automatically.
   > **Windows SmartScreen Note:** Because this installer is not code-signed yet, Windows may show *"Windows protected your PC"*. Click **More info → Run anyway** to proceed.
3. Launch **SecurePhoneCam**, scan the QR code with your phone (accept the local certificate prompt on first connect), and tap **Start Stream**.
4. Select **SecurePhoneCam** as your camera in Zoom, Google Meet, Microsoft Teams, or your browser.

## Included Components


- **`driver/` (C++17 DirectShow Virtual Camera DLL):** Registers natively as **`SecurePhoneCam`** in Zoom, Google Meet, Microsoft Teams, and browsers. Reads `1280x720` frames directly from user-restricted RAM.
- **`desktop/` (PySide6 Windows App):** Modern dark GUI with live preview, one-time QR pairing, Mirror/Rotate controls, USB Mode (ADB), and a 1-Click Kill Switch that wipes RAM and rotates the session token.
- **`installer/SecurePhoneCam.iss`:** Single-click Windows installer (`SecurePhoneCam-Setup.exe`) that bundles the app and silently registers `SecurePhoneCamDriver.dll` during setup.

## Security Architecture

1. **Zero Cloud / Local-Only:** Rejects all non-LAN / non-loopback IP addresses. Video never leaves your local Wi-Fi or USB cable.
2. **Ephemeral TLS + DTLS-SRTP:** Generates a fresh ECDSA P-256 certificate on every launch (deleted on exit) and encrypts all WebRTC media end-to-end.
3. **256-Bit One-Time Pairing Token + Single-Device Lock:** Embedded in the QR URL fragment (`#token=...`, scrubbed from browser history) and verified in constant time. Once one phone pairs, all other devices on the same Wi-Fi are rejected (`401 Unauthorized`).
4. **User-Only Shared Memory (Windows DACL):** Shared memory (`Local\SecurePhoneCam_Shm_v1`) uses SDDL `D:P(A;;GA;;;<CurrentUserSID>)` so only your logged-in Windows user account can read/write frames. Zero frames are written to disk, and disconnecting wipes the RAM buffer to zeros.

## Prerequisites (Windows Build Machine)

1. **Visual Studio 2022** (or Build Tools) with **Desktop development with C++** and **Windows 10/11 SDK**
2. **CMake** (3.20+)
3. **Python 3.11+** (64-bit)
4. *(Optional)* **Inno Setup 6** (`iscc.exe` in PATH) to produce `SecurePhoneCam-Setup.exe`

## Build & Run

1. Open **Developer Command Prompt for VS 2022** (or PowerShell) inside `SecurePhoneCam-Windows/`.
2. Run:
   ```bat
   build_all.bat
   ```
3. Run the generated `dist\installer\SecurePhoneCam-Setup.exe` (or register `dist\driver\SecurePhoneCamDriver.dll` manually via `regsvr32` in an Administrator terminal and launch `dist\desktop\SecurePhoneCam\SecurePhoneCam.exe`).
4. Scan the QR code with your phone (accept the local ephemeral TLS certificate warning on first connect), tap **Start Stream**, and select **`SecurePhoneCam`** in Zoom → Settings → Video.
