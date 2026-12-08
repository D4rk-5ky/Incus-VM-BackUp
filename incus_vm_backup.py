#!/usr/bin/env python3
"""Incus VM Backup launcher.

Runs the application in the `incus_vm_backup/` package next to this file, so that
`python3 incus_vm_backup.py ...` keeps working from any working directory. The package
folder takes precedence over this file of the same name when it is imported.
"""
import os
import sys

# The script's own folder, also when Python runs in safe-path/isolated mode (-P, -I).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from incus_vm_backup.app import install_signal_handlers, main  # noqa: E402

if __name__ == '__main__':
    # SIGTERM and SIGHUP follow the same cleanup path as Ctrl-C where Python can handle it.
    install_signal_handlers()
    sys.exit(main())
