"""
windows_service -- Galaxy V2 Windows Persistent Runtime
=======================================================

Provides Windows-specific components for running Galaxy AI
as a persistent background system:

- :mod:`windows_service.galaxy_service` -- Windows Service wrapper (pywin32)
- :mod:`windows_service.tray_icon`      -- System tray icon (pystray)

Quick Start::

    # Install as Windows service (admin required)
    python -m windows_service.galaxy_service install
    python -m windows_service.galaxy_service start

    # Or start at logon (no admin required)
    python main.py --autostart

    # Launch system tray
    python -m windows_service.tray_icon
"""

__all__ = [
    "galaxy_service",
    "tray_icon",
]
