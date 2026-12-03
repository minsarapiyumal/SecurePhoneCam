"""
Windows User-Only Shared Memory bridge to SecurePhoneCamDriver.dll.
- Uses Local\\SecurePhoneCam_Shm_v1 namespace (isolated to current Windows session).
- Applies a strict Windows DACL (SDDL: D:P(A;;GA;;;<CurrentUserSID>)) so ONLY the
  logged-in Windows user account can read or write camera frames in RAM.
- Zero disk writes; frames live exclusively in volatile memory.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import platform
import struct
import numpy as np

SHM_NAME = "Local\\SecurePhoneCam_Shm_v1"
SHM_MAGIC = 0x53504331  # "SPC1"
SHM_VERSION = 1
FRAME_WIDTH = 1280
FRAME_HEIGHT = 720
FRAME_CHANNELS = 3
FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT * FRAME_CHANNELS
HEADER_FMT = "<6I"  # magic, version, width, height, seq, active
HEADER_SIZE = struct.calcsize(HEADER_FMT)
TOTAL_SIZE = HEADER_SIZE + FRAME_BYTES


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]


class _TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


def _configure_win32_apis():
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []

    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    kernel32.LocalFree.restype = wintypes.HLOCAL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]

    kernel32.CreateFileMappingW.restype = wintypes.HANDLE
    kernel32.CreateFileMappingW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPCWSTR,
    ]

    kernel32.MapViewOfFile.restype = wintypes.LPVOID
    kernel32.MapViewOfFile.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]

    kernel32.UnmapViewOfFile.restype = wintypes.BOOL
    kernel32.UnmapViewOfFile.argtypes = [wintypes.LPCVOID]

    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]

    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]

    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.LPWSTR),
    ]

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.ULONG),
    ]
    return kernel32, advapi32


def _get_current_user_sid_string(kernel32, advapi32) -> str:
    """Retrieve the current Windows user SID string (e.g., S-1-5-21-...)."""
    TOKEN_QUERY = 0x0008
    TokenUser = 1
    h_token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(h_token)
    ):
        raise ctypes.WinError()

    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(h_token, TokenUser, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            h_token, TokenUser, buf, needed, ctypes.byref(needed)
        ):
            raise ctypes.WinError()
        token_user = ctypes.cast(buf, ctypes.POINTER(_TOKEN_USER)).contents
        sid_str_ptr = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(
            token_user.User.Sid, ctypes.byref(sid_str_ptr)
        ):
            raise ctypes.WinError()
        try:
            return sid_str_ptr.value
        finally:
            kernel32.LocalFree(sid_str_ptr)
    finally:
        kernel32.CloseHandle(h_token)


class SharedMemoryBridge:
    def __init__(self) -> None:
        self._is_windows = platform.system() == "Windows"
        self._kernel32 = None
        self._advapi32 = None
        self._hmap = None
        self._ptr = None
        self._seq = 0
        if self._is_windows:
            self._kernel32, self._advapi32 = _configure_win32_apis()
            self._init_windows_shm()

    def _init_windows_shm(self) -> None:
        kernel32 = self._kernel32
        advapi32 = self._advapi32

        # Build strict User-Only DACL granting Generic All ONLY to current user SID
        try:
            user_sid = _get_current_user_sid_string(kernel32, advapi32)
            sddl = f"D:P(A;;GA;;;{user_sid})"
        except OSError:
            # Fallback to Owner Rights (OW) if token query is restricted
            sddl = "D:P(A;;GA;;;OW)"

        sd_ptr = wintypes.LPVOID()
        SDDL_REVISION_1 = 1
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ):
            raise ctypes.WinError()

        try:
            sa = _SECURITY_ATTRIBUTES()
            sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
            sa.lpSecurityDescriptor = sd_ptr
            sa.bInheritHandle = False

            INVALID_HANDLE_VALUE = wintypes.HANDLE(-1)
            PAGE_READWRITE = 0x04
            FILE_MAP_ALL_ACCESS = 0x000F001F

            self._hmap = kernel32.CreateFileMappingW(
                INVALID_HANDLE_VALUE,
                ctypes.byref(sa),
                PAGE_READWRITE,
                0,
                TOTAL_SIZE,
                SHM_NAME,
            )
            if not self._hmap:
                raise ctypes.WinError()

            self._ptr = kernel32.MapViewOfFile(
                self._hmap, FILE_MAP_ALL_ACCESS, 0, 0, TOTAL_SIZE
            )
            if not self._ptr:
                kernel32.CloseHandle(self._hmap)
                self._hmap = None
                raise ctypes.WinError()

            self._write_header(active=0)
        finally:
            kernel32.LocalFree(sd_ptr)

    def _write_header(self, active: int) -> None:
        if not self._ptr:
            return
        hdr = struct.pack(
            HEADER_FMT,
            SHM_MAGIC,
            SHM_VERSION,
            FRAME_WIDTH,
            FRAME_HEIGHT,
            self._seq,
            active,
        )
        ctypes.memmove(self._ptr, hdr, HEADER_SIZE)

    def write_rgb_frame(self, rgb_frame: np.ndarray) -> None:
        """Convert top-down RGB24 to bottom-up BGR24 for DirectShow and write to RAM."""
        if not self._ptr:
            return
        bgr_bottom_up = np.ascontiguousarray(rgb_frame[::-1, :, ::-1], dtype=np.uint8)
        ctypes.memmove(self._ptr + HEADER_SIZE, bgr_bottom_up.ctypes.data, FRAME_BYTES)
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        self._write_header(active=1)

    def set_standby(self) -> None:
        """Immediately wipe pixel buffer in RAM and switch virtual camera to standby."""
        if not self._ptr:
            return
        ctypes.memset(self._ptr + HEADER_SIZE, 0, FRAME_BYTES)
        self._write_header(active=0)

    def close(self) -> None:
        if self._is_windows and self._kernel32:
            self.set_standby()
            if self._ptr:
                self._kernel32.UnmapViewOfFile(self._ptr)
                self._ptr = None
            if self._hmap:
                self._kernel32.CloseHandle(self._hmap)
                self._hmap = None
