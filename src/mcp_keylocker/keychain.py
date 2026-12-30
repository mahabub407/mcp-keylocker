"""The computer's own secure store, reached without any extra package.

* macOS: Keychain, through Security.framework
* Windows: Credential Manager, through advapi32
* Linux: Secret Service (GNOME Keyring, KWallet), through ``secret-tool``

A secret never goes on a command line, where other programs could read it from
the process list. There is no fallback to a file: with no secure store, every
command stops with an error.
"""

from __future__ import annotations

import queue
import re
import shutil
import subprocess
import threading
from typing import Callable, List, Optional

from .util import IS_MACOS, IS_WINDOWS, KeylockerError

SERVICE = "mcp-keylocker"


class KeychainError(KeylockerError):
    pass


class Keychain:
    """get returns None when there is no such key, and raises when the store can't be read."""

    label = "keychain"

    def get(self, name: str) -> Optional[str]:
        raise NotImplementedError

    def set(self, name: str, value: str) -> None:
        raise NotImplementedError

    def delete(self, name: str) -> bool:
        raise NotImplementedError


class PartedKeychain(Keychain):
    """For stores with a size limit per entry: a longer key is split over several entries."""

    MAX_BYTES = 0
    PARTS = "mcp-keylocker-parts:"

    def _read(self, entry: str) -> Optional[bytes]:
        raise NotImplementedError

    def _write(self, entry: str, name: str, data: bytes) -> None:
        raise NotImplementedError

    def _remove(self, entry: str) -> None:
        raise NotImplementedError

    def _count(self, data: Optional[bytes]) -> int:
        head = self.PARTS.encode()
        return int(data[len(head):]) if data and re.fullmatch(re.escape(head) + rb"\d+", data) else 0

    def _split(self, data: bytes) -> List[bytes]:
        out = []
        while data:
            cut = min(self.MAX_BYTES, len(data))
            while cut < len(data) and data[cut] & 0xC0 == 0x80:  # not inside a character
                cut -= 1
            out.append(data[:cut])
            data = data[cut:]
        return out

    def get(self, name: str) -> Optional[str]:
        data = self._read(name)
        if data is None:
            return None
        n = self._count(data)
        if n:
            pieces = [self._read(f"{name}#part{i}") for i in range(1, n + 1)]
            if any(p is None for p in pieces):
                raise KeychainError(f"Part of the key '{name}' is missing from the {self.label}. Store it again.")
            data = b"".join(pieces)  # type: ignore[arg-type]
        return data.decode("utf-8")

    def set(self, name: str, value: str) -> None:
        data = value.encode("utf-8")
        before, n = self._count(self._read(name)), 0
        if len(data) > self.MAX_BYTES:
            pieces = self._split(data)
            n = len(pieces)
            for i, piece in enumerate(pieces, 1):
                self._write(f"{name}#part{i}", name, piece)
            data = f"{self.PARTS}{n}".encode()
        self._write(name, name, data)
        for i in range(n + 1, before + 1):
            self._remove(f"{name}#part{i}")

    def delete(self, name: str) -> bool:
        data = self._read(name)
        if data is None:
            return False
        for i in range(1, self._count(data) + 1):
            self._remove(f"{name}#part{i}")
        self._remove(name)
        return True


# ------------------------------------------------------------------ Linux --


class SecretService(PartedKeychain):
    label = "Secret Service keyring"
    MAX_BYTES = 8000  # secret-tool cuts off anything past 8191 bytes, and stores what's left
    TIMEOUT = 60  # an unlock dialog may be waiting for the user

    def __init__(self) -> None:
        self.tool = shutil.which("secret-tool")
        if not self.tool:
            raise KeychainError(
                "No keychain found: the secret-tool command is missing. Install it with "
                "'sudo apt install libsecret-tools' (Debian, Ubuntu) or 'sudo dnf install libsecret' (Fedora)."
            )

    def _run(self, args, data: Optional[bytes] = None) -> "subprocess.CompletedProcess[bytes]":
        try:
            return subprocess.run(
                [self.tool, *args],
                input=data if data is not None else b"",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise KeychainError("The keyring didn't answer in 60 seconds. It may be locked; unlock it and try again.") from None

    @staticmethod
    def _problem(p) -> KeychainError:
        detail = p.stderr.decode("utf-8", "replace").strip().splitlines()
        return KeychainError(
            "The keyring can't be reached: " + (detail[-1] if detail else f"secret-tool exit {p.returncode}")
            + ". It needs a desktop session with GNOME Keyring or KWallet running and unlocked."
        )

    def _read(self, entry: str) -> Optional[bytes]:
        p = self._run(["lookup", "service", SERVICE, "account", entry])
        if p.returncode == 0:
            return p.stdout
        if p.stderr.strip():
            raise self._problem(p)
        return None

    def _write(self, entry: str, name: str, data: bytes) -> None:
        p = self._run(["store", f"--label=MCP key {entry}", "service", SERVICE, "account", entry], data)
        if p.returncode != 0 or p.stderr.strip():
            raise self._problem(p)

    def _remove(self, entry: str) -> None:
        p = self._run(["clear", "service", SERVICE, "account", entry])
        if p.returncode != 0:
            raise self._problem(p)


# ------------------------------------------------------------------ macOS --


def in_time(call: Callable[[], int], seconds: float, message: str) -> int:
    """Run a system call that may be waiting for a dialog nobody can see."""
    done: "queue.Queue[int]" = queue.Queue()
    threading.Thread(target=lambda: done.put(call()), daemon=True).start()
    try:
        return done.get(timeout=seconds)
    except queue.Empty:
        raise KeychainError(message) from None


class MacKeychain(Keychain):
    label = "macOS Keychain"
    TIMEOUT = 60  # a password or permission dialog may be waiting for the user

    NOT_FOUND = -25300
    DUPLICATE = -25299
    REASONS = {
        -25308: "the keychain is locked and can't ask for a password here; unlock it and try again",
        -25293: "the password was refused",
        -128: "the request was cancelled",
        -25307: "there is no default keychain",
    }

    def __init__(self) -> None:
        import ctypes
        import ctypes.util

        self.ct = ctypes
        sec = ctypes.util.find_library("Security")
        cf = ctypes.util.find_library("CoreFoundation")
        if not sec or not cf:
            raise KeychainError("Security.framework can't be loaded.")
        self.sec = ctypes.CDLL(sec)
        self.cf = ctypes.CDLL(cf)
        vp, lng = ctypes.c_void_p, ctypes.c_long
        for lib, fn, res, args in (
            (self.cf, "CFStringCreateWithBytes", vp, [vp, ctypes.c_char_p, lng, ctypes.c_uint32, ctypes.c_bool]),
            (self.cf, "CFDataCreate", vp, [vp, ctypes.c_char_p, lng]),
            (self.cf, "CFDataGetLength", lng, [vp]),
            (self.cf, "CFDataGetBytePtr", vp, [vp]),
            (self.cf, "CFDictionaryCreate", vp, [vp, ctypes.POINTER(vp), ctypes.POINTER(vp), lng, vp, vp]),
            (self.cf, "CFRelease", None, [vp]),
            (self.cf, "CFRetain", vp, [vp]),
            (self.sec, "SecItemAdd", ctypes.c_int32, [vp, vp]),
            (self.sec, "SecItemUpdate", ctypes.c_int32, [vp, vp]),
            (self.sec, "SecItemCopyMatching", ctypes.c_int32, [vp, ctypes.POINTER(vp)]),
            (self.sec, "SecItemDelete", ctypes.c_int32, [vp]),
        ):
            f = getattr(lib, fn)
            f.restype, f.argtypes = res, args
        self.key_cb = ctypes.addressof(ctypes.c_char.in_dll(self.cf, "kCFTypeDictionaryKeyCallBacks"))
        self.val_cb = ctypes.addressof(ctypes.c_char.in_dll(self.cf, "kCFTypeDictionaryValueCallBacks"))

    def _const(self, name: str, lib=None):
        return self.ct.c_void_p.in_dll(lib or self.sec, name).value

    def _dict(self, items):
        """Build a CFDictionary from {constant name: str | bytes | constant pointer}."""
        vp = self.ct.c_void_p
        made, keys, vals = [], [], []
        for k, v in items:
            keys.append(self._const(k))
            if isinstance(v, str):
                raw = v.encode("utf-8")
                v = self.cf.CFStringCreateWithBytes(None, raw, len(raw), 0x08000100, False)
                made.append(v)
            elif isinstance(v, bytes):
                v = self.cf.CFDataCreate(None, v, len(v))
                made.append(v)
            vals.append(v)
        n = len(keys)
        d = self.cf.CFDictionaryCreate(None, (vp * n)(*keys), (vp * n)(*vals), n, self.key_cb, self.val_cb)
        for m in made:  # the dictionary holds its own reference
            self.cf.CFRelease(m)
        return d

    def _query(self, name: str):
        return [
            ("kSecClass", self._const("kSecClassGenericPassword")),
            ("kSecAttrService", SERVICE),
            ("kSecAttrAccount", name),
        ]

    def _call(self, fn, *args) -> int:
        held = [a for a in args if isinstance(a, int)]  # a call that outlives its time limit still needs these
        for a in held:
            self.cf.CFRetain(a)

        def call() -> int:
            try:
                return fn(*args)
            finally:
                for a in held:
                    self.cf.CFRelease(a)

        return in_time(
            call, self.TIMEOUT,
            "The macOS Keychain didn't answer in 60 seconds. It may be locked or showing a dialog; answer it and try again.",
        )

    def _fail(self, status: int) -> KeychainError:
        return KeychainError("macOS Keychain error: " + self.REASONS.get(status, f"code {status}"))

    def get(self, name: str) -> Optional[str]:
        true = self._const("kCFBooleanTrue", self.cf)
        q = self._dict(self._query(name) + [("kSecReturnData", true), ("kSecMatchLimit", self._const("kSecMatchLimitOne"))])
        out = self.ct.c_void_p()
        try:
            status = self._call(self.sec.SecItemCopyMatching, q, self.ct.byref(out))
        finally:
            self.cf.CFRelease(q)
        if status == self.NOT_FOUND:
            return None
        if status != 0:
            raise self._fail(status)
        try:
            n = self.cf.CFDataGetLength(out)
            return self.ct.string_at(self.cf.CFDataGetBytePtr(out), n).decode("utf-8") if n else ""
        finally:
            self.cf.CFRelease(out)

    def set(self, name: str, value: str) -> None:
        raw = value.encode("utf-8")
        item = self._dict(self._query(name) + [("kSecAttrLabel", f"MCP key {name}"), ("kSecValueData", raw)])
        try:
            status = self._call(self.sec.SecItemAdd, item, None)
        finally:
            self.cf.CFRelease(item)
        if status == self.DUPLICATE:
            q, change = self._dict(self._query(name)), self._dict([("kSecValueData", raw)])
            try:
                status = self._call(self.sec.SecItemUpdate, q, change)
            finally:
                self.cf.CFRelease(q)
                self.cf.CFRelease(change)
        if status != 0:
            raise self._fail(status)

    def delete(self, name: str) -> bool:
        q = self._dict(self._query(name))
        try:
            status = self._call(self.sec.SecItemDelete, q)
        finally:
            self.cf.CFRelease(q)
        if status == self.NOT_FOUND:
            return False
        if status != 0:
            raise self._fail(status)
        return True


# ---------------------------------------------------------------- Windows --


class WindowsCredentials(PartedKeychain):
    label = "Windows Credential Manager"

    MAX_BYTES = 2560  # CRED_MAX_CREDENTIAL_BLOB_SIZE
    NOT_FOUND = 1168

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.c_void_p),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        self.ct, self.CREDENTIAL = ctypes, CREDENTIAL
        api = ctypes.WinDLL("advapi32", use_last_error=True)
        pcred = ctypes.POINTER(CREDENTIAL)
        api.CredWriteW.argtypes, api.CredWriteW.restype = [pcred, wintypes.DWORD], wintypes.BOOL
        api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pcred)]
        api.CredReadW.restype = wintypes.BOOL
        api.CredDeleteW.argtypes, api.CredDeleteW.restype = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD], wintypes.BOOL
        api.CredFree.argtypes, api.CredFree.restype = [ctypes.c_void_p], None
        self.api, self.pcred = api, pcred

    @staticmethod
    def _target(entry: str) -> str:
        return f"{SERVICE}:{entry}"

    def _fail(self) -> KeychainError:
        code = self.ct.get_last_error()
        return KeychainError(f"Windows Credential Manager error {code}: {self.ct.FormatError(code).strip()}")

    def _read(self, entry: str) -> Optional[bytes]:
        p = self.pcred()
        if not self.api.CredReadW(self._target(entry), 1, 0, self.ct.byref(p)):
            if self.ct.get_last_error() == self.NOT_FOUND:
                return None
            raise self._fail()
        try:
            n = p.contents.CredentialBlobSize
            return self.ct.string_at(p.contents.CredentialBlob, n) if n else b""
        finally:
            self.api.CredFree(p)

    def _write(self, entry: str, name: str, blob: bytes) -> None:
        buf = self.ct.create_string_buffer(blob, len(blob) or 1)
        cred = self.CREDENTIAL()
        cred.Type = 1  # generic
        cred.TargetName = self._target(entry)
        cred.UserName = name
        cred.Comment = "MCP server key"
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = self.ct.cast(buf, self.ct.c_void_p)
        cred.Persist = 2  # this computer, this user
        if not self.api.CredWriteW(self.ct.byref(cred), 0):
            raise self._fail()

    def _remove(self, entry: str) -> None:
        if not self.api.CredDeleteW(self._target(entry), 1, 0) and self.ct.get_last_error() != self.NOT_FOUND:
            raise self._fail()


_lock = threading.Lock()
_current: Optional[Keychain] = None


def keychain() -> Keychain:
    global _current
    with _lock:
        if _current is None:
            if IS_MACOS:
                _current = MacKeychain()
            elif IS_WINDOWS:
                _current = WindowsCredentials()
            else:
                _current = SecretService()
        return _current


def use(kc: Optional[Keychain]) -> None:
    """Swap the store. Only the tests call this."""
    global _current
    _current = kc


def store_checked(name: str, value: str) -> None:
    """Store a key and read it back, so a config is never rewritten around a key that didn't arrive."""
    kc = keychain()
    kc.set(name, value)
    if kc.get(name) != value:
        raise KeychainError(f"The {kc.label} didn't give '{name}' back unchanged. The config was left as it was.")
