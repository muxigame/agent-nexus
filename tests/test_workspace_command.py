import pytest

from agent_nexus.workspace_command import needs_workspace


@pytest.mark.parametrize("command", [
    "mkdir a", "MD a", "touch foo.txt", "New-Item -Type File a", "ni -Type Directory a",
    "cp a b", "copy a b", "Copy-Item a b", "xcopy a b", "robocopy a b",
    "git clone sample-repo", "ls; mkdir a", "echo hello > a.txt", "echo hi >>a",
    'echo hello 2>"fixture file.txt"', "ls | tee file", "ls | Tee-Object file",
    "ls | Out-File file", "Set-Content a hi", "Add-Content a hi", "ls\nmkdir b",
])
def test_warns_on_common_creators(command):
    assert needs_workspace(command)


@pytest.mark.parametrize("command", [
    "ls", "dir", "pwd", "Get-Location", "Get-ChildItem", "git status", "python --version",
    "echo 'mkdir foo'", 'echo "output > file is documentation"', "ls 2>&1",
    "ls >/dev/null", 'dir >"NUL"', "Write-Output hello >$null", "ls | findstr touch",
])
def test_probes_and_literal_text_are_not_blocked(command):
    assert not needs_workspace(command)
