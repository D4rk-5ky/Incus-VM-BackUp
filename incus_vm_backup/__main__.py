"""Allow `python3 -m incus_vm_backup ...` (from the folder that contains the package)."""
import sys

from incus_vm_backup.app import install_signal_handlers, main

if __name__ == '__main__':
    install_signal_handlers()
    sys.exit(main())
