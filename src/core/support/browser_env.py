"""Browser environment — system Chrome/Edge discovery, shared by browser_tool
and web_record_tool (both must launch the same browser family).
"""

import shutil
from pathlib import Path

# Candidate system Chrome/Edge executables, in preference order.
_CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    str(Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_system_chrome():
    """Locate a system Chrome or Edge executable. Returns absolute path or None.

    Preference order: well-known install paths, then PATH lookup (which/where).
    """
    for cand in _CHROME_CANDIDATES:
        try:
            if Path(cand).is_file():
                return cand
        except Exception:
            continue
    for name in ("chrome.exe", "chrome", "msedge.exe", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None
