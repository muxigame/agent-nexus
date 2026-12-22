import pytest
from agent_nexus.live_exec_audit import _PUBLIC_COMMANDS
from agent_nexus.live_exec_summary import safe_summary

HIDDEN=" \u2026 \u53c2\u6570\u9690\u85cf"

@pytest.mark.parametrize("command",sorted(_PUBLIC_COMMANDS))
def test_old_literal_public_allowlist_remains_safe(command):
    assert safe_summary(command)==command

@pytest.mark.parametrize(("command","prefix"),[
    ("git status --short -- /private/project","git status --short"),
    ("git diff --check 'private.txt'","git diff --check"),
    ("git rev-parse --verify refs/private/name","git rev-parse --verify"),
    ("git rev-parse --verify --short refs/heads/private","git rev-parse --verify --short"),
    ("python -B -m pytest -q tests/private.py","python -B -m pytest -q"),
    ("python -B -m xprivate -q","python -B -m"),
    ("pytest -q -k private value","pytest -q"),
    ("node --test ./fixture-private","node --test"),
    ("PYTHONHOME=private python --version","exec_command"),
    ("$PRIVATE=42; Get-Item path","exec_command"),
    ("git status && $private","git status"),
    ("git status; az-token","git"),
    ("git status\nprivate","git"),
    ("git status\rprivate","git"),
    ("\n git status","exec_command"),
    ("git\x60 status private","exec_command"),
    (" git\tstatus -b --secret=ABCDEF","git status -b"),
    ("git status --short=syntheticsecret","git status"),
    ("git -c http.extraheader=Authorization: get","git"),
    ('"C:\\Private\\git.exe" status',"exec_command"),
    ("C:\\Private\\git.exe status","exec_command"),
    ("python -B -c 'summary contains token'","python -B"),
    ("node -e 'private script'","node"),
    ("powershell -NoProfile -EncodedCommand cHJpdmF0ZQ==","powershell -NoProfile"),
    ("pwsh -nopROFILE -NonInteractive -Command 'private'","pwsh -NoProfile -NonInteractive"),
    ("Get-Item -LiteralPath 'C:\\Private\\secret'","Get-Item -LiteralPath"),
    ("Get-ChildItem -Force -Recurse C:\\Private","Get-ChildItem -Force -Recurse"),
    ("Get-Item -LiteralPath -Force private","Get-Item -LiteralPath"),
    ("Get-Item -Path='private'","Get-Item"),
    ("Get-Item $(secret)","Get-Item"),
    ("Get-Item \x60.\\private","Get-Item"),
    ("Get-Item @private","Get-Item"),
    ("G\u0435t-Item private","exec_command"),
    ("git\u2003status private","exec_command"),
    ("git status "+" " * 400+"private","git status"),
    (None,"exec_command"),
])
def test_unsafe_values_never_display(command,prefix):
    assert safe_summary(command)==prefix+HIDDEN

@pytest.mark.parametrize("command",[
    "git rev-parse --show-toplevel", "python -B -m pytest -q",
    "node --test", "pytest -q", "Get-ChildItem -Recurse -File",
])
def test_safe_complete_prefix_is_not_marked_partial(command):
    assert safe_summary(command)==command
