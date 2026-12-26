"""Private files. A missing ACL API or unreadable DACL never counts as verified."""
from __future__ import annotations

import os
import stat
from functools import lru_cache
from pathlib import Path


def _windows_command(tool, *args):
    import subprocess
    if not os.environ.get("SystemRoot"):
        raise OSError("SystemRoot unavailable")
    exe = Path(os.environ["SystemRoot"]) / "System32" / (tool + ".exe")
    try:
        return subprocess.run([str(exe), *args], check=True, timeout=5, capture_output=True,
                              creationflags=subprocess.CREATE_NO_WINDOW).stdout
    except subprocess.SubprocessError as exc:
        raise OSError(f"{tool} unavailable or failed") from exc


@lru_cache(maxsize=1)
def _user_sid():
    import re
    line = _windows_command("whoami", "/user", "/fo", "csv", "/nh")
    match = re.search(rb'"(S-1-[0-9-]+)"\s*$', line)
    if not match:
        raise OSError("current SID unavailable")
    return match[1].decode("ascii")


def _win_security_apis():
    import ctypes as c
    from ctypes import wintypes as w
    adv, kernel = c.WinDLL("advapi32"), c.WinDLL("kernel32")
    pvoid = c.POINTER(c.c_void_p)
    adv.GetNamedSecurityInfoW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, pvoid, pvoid, pvoid, pvoid, pvoid]
    adv.GetNamedSecurityInfoW.restype = w.DWORD
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        c.c_void_p, w.DWORD, w.DWORD, pvoid, c.POINTER(w.ULONG)]
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = w.BOOL
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, pvoid, c.POINTER(w.ULONG)]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    adv.GetSecurityDescriptorOwner.argtypes = [c.c_void_p, pvoid, c.POINTER(w.BOOL)]
    adv.GetSecurityDescriptorOwner.restype = w.BOOL
    adv.GetSecurityDescriptorDacl.argtypes = [c.c_void_p, c.POINTER(w.BOOL), pvoid, c.POINTER(w.BOOL)]
    adv.GetSecurityDescriptorDacl.restype = w.BOOL
    adv.SetNamedSecurityInfoW.argtypes = [
        w.LPWSTR, w.DWORD, w.DWORD, c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p]
    adv.SetNamedSecurityInfoW.restype = w.DWORD
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    return c, w, adv, kernel


def _windows_descriptor(path):
    """Read SDDL instead of parsing localized icacls display output."""
    c, _, adv, kernel = _win_security_apis()
    desc, text = c.c_void_p(), c.c_void_p()
    info = 1 | 4  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    if adv.GetNamedSecurityInfoW(str(path), 1, info, None, None, None, None, c.byref(desc)):
        raise OSError("cannot inspect DACL")
    try:
        if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(desc, 1, info, c.byref(text), None):
            raise OSError("cannot decode DACL")
        return c.wstring_at(text.value)
    finally:
        if text.value:
            kernel.LocalFree(text)
        kernel.LocalFree(desc)


def _apply_windows_acl(path: Path, sid: str, directory: bool) -> None:
    """Apply an exclusive, protected DACL (and user owner) directly via Win32 Security APIs."""
    c, w, adv, kernel = _win_security_apis()
    flags = "OICI" if directory else ""
    sddl = f"O:{sid}D:P(A;{flags};FA;;;{sid})"
    sd = c.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, c.byref(sd), None):
        raise OSError("cannot build security descriptor")
    try:
        owner, dacl = c.c_void_p(), c.c_void_p()
        present, defaulted = w.BOOL(), w.BOOL()
        if not adv.GetSecurityDescriptorOwner(sd, c.byref(owner), c.byref(defaulted)):
            raise OSError("cannot extract owner SID")
        if not adv.GetSecurityDescriptorDacl(sd, c.byref(present), c.byref(dacl), c.byref(defaulted)) or not present.value:
            raise OSError("cannot extract exclusive DACL")
        # SE_FILE_OBJECT=1; OWNER=0x1, DACL=0x4, PROTECTED_DACL=0x80000000
        rc = adv.SetNamedSecurityInfoW(str(path), 1, 0x80000005, owner, None, dacl, None)
        if rc != 0:
            # Non-admin callers already own files they created; retry protected DACL alone.
            rc = adv.SetNamedSecurityInfoW(str(path), 1, 0x80000004, None, None, dacl, None)
        if rc != 0:
            raise OSError(f"SetNamedSecurityInfoW failed ({rc})")
    finally:
        if sd.value:
            kernel.LocalFree(sd)


@lru_cache(maxsize=4)
def _canonical_principal(sid: str) -> str:
    """Resolve Windows SDDL canonical alias for a SID (e.g. RID-500 local admin -> 'LA')."""
    if os.name != "nt":
        return sid
    try:
        c, _, adv, kernel = _win_security_apis()
    except (OSError, AttributeError):
        return sid
    sd, text = c.c_void_p(), c.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(f"O:{sid}", 1, c.byref(sd), None):
        return sid
    try:
        if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 1, c.byref(text), None):
            return sid
        out = c.wstring_at(text.value)
        return out[2:] if out.startswith("O:") else sid
    finally:
        if text.value:
            kernel.LocalFree(text)
        if sd.value:
            kernel.LocalFree(sd)


def _exclusive(sddl, sid, directory, *, alias: str | None = None, allow_inherited: bool = False):
    import re
    flags = "(?:OICI|CIOI)" if directory else ""
    principals = [sid] + ([alias] if alias and alias != sid else [])
    for principal in principals:
        user = re.escape(principal)
        if re.fullmatch(rf"O:{user}D:P(?:AI)?\(A;{flags};(?:FA|0x1f01ff);;;{user}\)", sddl, re.IGNORECASE):
            return True
        if allow_inherited and not directory and re.fullmatch(
            rf"O:{user}D:AI\(A;ID;(?:FA|0x1f01ff);;;{user}\)", sddl, re.IGNORECASE
        ):
            return True
    return False


def is_link(path: Path) -> bool:
    st = path.lstat()
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def check_private(path: Path, *, allow_inherited_from_private_parent: bool = False) -> tuple[str, str]:
    try:
        if is_link(path):
            return "FAIL", "link or reparse point"
        st = path.lstat()
        directory = stat.S_ISDIR(st.st_mode)
        if os.name == "nt":
            sid = _user_sid()
            alias = _canonical_principal(sid)
            sddl = _windows_descriptor(path)
            if _exclusive(sddl, sid, directory, alias=alias):
                return "PASS", "user DACL verified"
            if (
                allow_inherited_from_private_parent
                and not directory
                and _exclusive(sddl, sid, False, alias=alias, allow_inherited=True)
                and check_private(path.parent)[0] == "PASS"
            ):
                return "PASS", "inherited exclusive user DACL verified"
            return "FAIL", f"not an exclusive user DACL ({sddl})"
        mode = stat.S_IMODE(st.st_mode)
        if st.st_uid != os.geteuid() or mode != (0o700 if directory else 0o600):
            return "FAIL", f"owner/mode {mode:04o}"
        return "PASS", f"{mode:04o}"
    except (OSError, AttributeError, KeyError, ValueError) as exc:
        return "WARN", f"permission check unavailable ({type(exc).__name__})"


def restrict_private(path: Path) -> None:
    if is_link(path):
        raise PermissionError("refusing to follow link")
    directory = path.is_dir()
    if os.name == "nt":
        _apply_windows_acl(path, _user_sid(), directory)
    else:
        os.chmod(path, 0o700 if directory else 0o600)
    status, detail = check_private(path)
    if status != "PASS":
        raise PermissionError(detail)


def create_private_file(path: Path, data: bytes) -> None:
    """Publish atomically in a trusted directory. Secure the empty file before writing."""
    import tempfile
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            restrict_private(temp)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
