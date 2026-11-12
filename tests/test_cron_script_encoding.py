"""Regression (2026-11-11 mojibake incident): cron no_agent scripts printing
Chinese garbled through two encoding traps —

1. .ps1: PowerShell 5.1 reads a BOM-less UTF-8 script as ANSI/GBK, so
   Chinese string literals garble at PARSE time (write_file emits BOM-less
   UTF-8). The runner must normalize to a BOM'd copy and force UTF-8 output.
2. .py: a child python on a piped stdout defaults to the ANSI codepage
   (cp936) unless PYTHONUTF8/PYTHONIOENCODING is set — the runner must
   inject both.

The script file itself is the exact artifact write_file produces (BOM-less
UTF-8).
"""

from core.services.scheduler import _run_job_script


def _write_script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")  # write_file semantics: no BOM
    return str(p)


def test_ps1_chinese_output_not_garbled(tmp_path):
    path = _write_script(
        tmp_path, "clock_report.ps1",
        "$now = Get-Date\n"
        "$cn = $now.ToString(\"HH:mm:ss\")\n"
        "Write-Output \"叮~ 现在是 $cn\"\n")
    out, wake = _run_job_script(path, 60)
    assert wake is True
    assert "现在是" in out
    assert "鍙" not in out and "鐜" not in out  # the GBK-misread glyphs
    assert "14:" in out or "15:" in out or ":" in out  # the time made it


def test_py_chinese_output_not_garbled(tmp_path):
    path = _write_script(
        tmp_path, "clock.py",
        "# -*- coding: utf-8 -*-\nprint('叮~ 现在是 14:14:36')\n")
    out, wake = _run_job_script(path, 60)
    assert wake is True
    assert "现在是 14:14:36" in out
    assert "鍙" not in out and "涓" not in out  # neither mis-decode direction
