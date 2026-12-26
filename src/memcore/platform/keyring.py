"""Non-shell API key lookup for the explicitly selected provider."""
from __future__ import annotations

import os
import subprocess
import sys


def _credential(service: str) -> str:
    import ctypes as c
    from ctypes import wintypes as w

    class Credential(c.Structure):
        _fields_ = [
            ("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", w.LPWSTR),
            ("Comment", w.LPWSTR), ("LastWritten", w.FILETIME),
            ("CredentialBlobSize", w.DWORD), ("CredentialBlob", c.c_void_p),
            ("Persist", w.DWORD), ("AttributeCount", w.DWORD), ("Attributes", c.c_void_p),
            ("TargetAlias", w.LPWSTR), ("UserName", w.LPWSTR),
        ]

    api = c.WinDLL("advapi32")
    entry = c.POINTER(Credential)()
    api.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(type(entry))]
    api.CredReadW.restype = w.BOOL
    api.CredFree.argtypes = [c.c_void_p]
    api.CredFree.restype = None
    if not api.CredReadW(service, 1, 0, c.byref(entry)):  # CRED_TYPE_GENERIC
        return ""
    try:
        item = entry.contents
        if not item.CredentialBlob or not 0 < item.CredentialBlobSize <= 2560:
            return ""
        blob = c.string_at(item.CredentialBlob, item.CredentialBlobSize)
        return blob.decode("utf-16-le").rstrip("\0").strip()
    finally:
        api.CredFree(entry)


def resolve_api_key(env_var: str = "MEMCORE_API_KEY", keychain_service: str = "") -> str:
    value = os.environ.get(env_var, "").strip() if env_var else ""
    if value:
        return value
    services = [keychain_service] if keychain_service else [env_var, "memcore", "deepseek-api"]
    for service in dict.fromkeys(filter(None, services)):
        try:
            if sys.platform == "win32":
                value = _credential(service)
            else:
                if sys.platform == "darwin":
                    argv = ["security", "find-generic-password", "-s", service, "-w"]
                elif sys.platform.startswith("linux"):
                    argv = ["secret-tool", "lookup", "service", service]
                else:
                    return ""
                proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                      text=True, timeout=2, check=False)
                value = proc.stdout.strip() if not proc.returncode else ""
            if value:
                return value
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            continue
    return ""
