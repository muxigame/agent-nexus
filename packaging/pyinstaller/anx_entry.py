"""The frozen ``anx`` (PyInstaller onedir, packaging/pyinstaller/anx.spec): the same entry point as the ``anx``
console script, so every verb, hidden ones included (self-check, session-helper, approve-mcp, __fileops, __encoders), is here.
"""
import sys

from agent_nexus.cli import main

if __name__ == "__main__":
    sys.exit(main())
