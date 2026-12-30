; Agent Nexus installer hooks (docs/design.md section 9.7).
;
; One way to install (installMode "perMachine", administrator): the core is the Windows service AgentNexus
; (LocalSystem) with its root in %ProgramData%\AgentNexus -- the same split as the Ubuntu package. A core inside
; the person's own login could show only that login's desktop: not the lock screen, a UAC prompt, or the logon
; screen of a PC whose Remote Desktop session was closed. `--setup-system` prepares the runtime and (re)starts
; the service; the window is a per-user viewer started at logon. The core updates itself (agent_nexus/linux_update.py).
;
; Per-user installations of 0.8.77 and older turn into that by themselves, with one UAC prompt and nothing else:
; their updater runs this installer without rights ($ForUser, installer.nsi .onInit), which updates them where they
; are and keeps a copy of itself as %LOCALAPPDATA%\AgentNexus\system-setup.exe. The new core starts that copy
; through UAC once somebody is at the computer (agent_nexus/system_install.py); `--setup-system` then moves their
; data and removes them. Until then, and when nobody agrees, they go on running and updating as before.
;
; The data root is kept unless the user ticks the uninstaller's "delete application data".

!include WinMessages.nsh  ; WM_SETTINGCHANGE: open Explorer windows pick up the PATH that --install-cli changed
!include LogicLib.nsh

; 1 once ANX_STOP_SYSTEM stopped the service: a failed install starts it again (installer.nsi .onInstFailed).
Var AnxServiceStopped

; The service (it holds agent-nexus.exe) and every user's window.
;
; The service is asked to stop and given a minute (stopping the core and its plugins takes up to
; ~30 s; one that was still starting takes longer). Only a service that is still not Stopped then has
; its process (session 0) killed, with the SCM's restart-on-failure turned off first: killing it while
; it stops by itself made the SCM count a crash and start it again in the middle of the install.
; (--setup-system, or the POSTINSTALL fallback, puts the failure actions back.) The PowerShell exits
; 2 for "not stopped", 0 otherwise (also when there is no service).
!macro ANX_STOP_SYSTEM
  DetailPrint "Stopping the Agent Nexus service..."
  nsExec::Exec `powershell -NoProfile -ExecutionPolicy Bypass -Command "$$s = Get-Service AgentNexus -ErrorAction SilentlyContinue; if (-not $$s) { exit 0 }; if ($$s.Status -ne 'Stopped') { try { $$s.Stop() } catch {}; try { $$s.WaitForStatus('Stopped', '00:01:00') } catch {} }; $$s.Refresh(); if ($$s.Status -ne 'Stopped') { exit 2 }; exit 0"`
  Pop $0
  ${If} $0 == 2
    DetailPrint "The Agent Nexus service did not stop; ending its process..."
    nsExec::Exec 'sc.exe failure AgentNexus reset= 0 actions= ""'
    Pop $0
    nsExec::Exec 'taskkill /F /T /FI "SESSION eq 0" /IM agent-nexus.exe'
    Pop $0
  ${EndIf}
  StrCpy $AnxServiceStopped 1
  ; every user's window (sessions 1 and up): it holds agent-nexus.exe too
  nsExec::Exec 'taskkill /F /FI "SESSION ne 0" /IM agent-nexus.exe'
  Pop $0
!macroend

; The service as the pre-install step found it: failure actions back (ANX_STOP_SYSTEM may have
; cleared them) and started (1056, already running, is fine; no service: nothing happens).
!macro ANX_START_SYSTEM
  nsExec::Exec 'sc.exe failure AgentNexus reset= 86400 actions= restart/5000/restart/5000/restart/30000'
  Pop $0
  nsExec::Exec 'sc.exe start AgentNexus'
  Pop $0
!macroend

; The core, plugins and window a user runs from their own installation: the same clean stop the updater uses.
!macro ANX_SHUTDOWN_MANAGER
  ${If} ${FileExists} "$INSTDIR\agent-nexus.exe"
    DetailPrint "Stopping Agent Nexus..."
    ExecWait '"$INSTDIR\agent-nexus.exe" --shutdown-manager --timeout 20'
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREINSTALL
  ${If} $ForUser = 1
    !insertmacro ANX_SHUTDOWN_MANAGER
  ${Else}
    !insertmacro ANX_STOP_SYSTEM
  ${EndIf}
!macroend

; Unpack the frozen runtime (runtime\<tag>\core\anx.exe and the frozen builtins: no Python environment is
; built and nothing is downloaded) and run its core's self-check, so the first start after an install or update
; needs no preparation (9.7).
!macro NSIS_HOOK_POSTINSTALL
  ${If} $ForUser = 1
    nsExec::ExecToLog '"$INSTDIR\agent-nexus.exe" --prepare-runtime'
    Pop $0
    ; complete or not there at all: the core runs what it finds under that name
    ${If} ${FileExists} "$LOCALAPPDATA\AgentNexus\*.json"
      CopyFiles /SILENT /FILESONLY "$EXEPATH" "$LOCALAPPDATA\AgentNexus\system-setup.new"
      Delete "$LOCALAPPDATA\AgentNexus\system-setup.exe"
      Rename "$LOCALAPPDATA\AgentNexus\system-setup.new" "$LOCALAPPDATA\AgentNexus\system-setup.exe"
    ${EndIf}
  ${Else}
    DetailPrint "正在设置 Agent Nexus 系统服务（准备运行环境），请稍候..."
    nsExec::ExecToLog '"$INSTDIR\agent-nexus.exe" --setup-system'
    Pop $0
    ${If} $0 != 0
      DetailPrint "系统服务没有设置好（$0，详见 %ProgramData%\AgentNexus\.anx\logs\setup-system.log）：请以管理员身份运行 agent-nexus.exe --setup-system"
    ${EndIf}
    ; Whatever --setup-system reported, the service the pre-install step stopped runs again (it
    ; starts the service itself on success, and even after most failures; this covers the rest).
    !insertmacro ANX_START_SYSTEM
  ${EndIf}
  ; anx for the owner's own terminals: $INSTDIR\bin (the native forwarder anx.exe, its anx.root and the Git Bash
  ; anx) appended to this install scope's PATH (cli_path.rs; also refreshes the copy after an update). Terminals
  ; opened from now on find it.
  nsExec::ExecToLog '"$INSTDIR\agent-nexus.exe" --install-cli'
  Pop $0
  SendMessage ${HWND_BROADCAST} ${WM_SETTINGCHANGE} 0 "STR:Environment" /TIMEOUT=5000
  ${If} $0 == 0
    DetailPrint "新开的终端里可以直接运行 anx"
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  ; A real uninstall: the running core first removes the agent-nexus entries it wrote into the CLIs' own MCP
  ; config (as each CLI's user), so no CLI is left pointing at a dead http://127.0.0.1:<port>/mcp.
  ${If} $UpdateMode <> 1
    ; (LogicLib, not a relative jump: a plugin call such as nsExec::Exec is several instructions)
    ${If} ${FileExists} "$INSTDIR\agent-nexus.exe"
      DetailPrint "Removing the Agent Nexus MCP entries from the CLIs' config..."
      ExecWait '"$INSTDIR\agent-nexus.exe" --unlink-mcp'
      ; and the PATH entry --install-cli added (only that one)
      nsExec::Exec '"$INSTDIR\agent-nexus.exe" --remove-cli'
      Pop $0
    ${EndIf}
    SendMessage ${HWND_BROADCAST} ${WM_SETTINGCHANGE} 0 "STR:Environment" /TIMEOUT=5000
  ${EndIf}
  ${If} $ForUser = 1
    !insertmacro ANX_SHUTDOWN_MANAGER
  ${Else}
    ${If} $UpdateMode <> 1
      DetailPrint "Removing the Agent Nexus service..."
      nsExec::Exec '"$INSTDIR\agent-nexus.exe" --remove-system'
      Pop $0
    ${EndIf}
    !insertmacro ANX_STOP_SYSTEM
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ; An update keeps the user's autostart choice; a real uninstall removes it.
  ${If} $UpdateMode <> 1
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "Agent Nexus"
    ; the anx folder (the uninstaller only removes the files it installed itself)
    Delete "$INSTDIR\bin\anx.exe"
    Delete "$INSTDIR\bin\anx.exe.old"
    Delete "$INSTDIR\bin\anx.exe.new"
    Delete "$INSTDIR\bin\anx"
    Delete "$INSTDIR\bin\anx.cmd"
    Delete "$INSTDIR\bin\anx.root"
    RMDir "$INSTDIR\bin"
  ${EndIf}
  ${If} $DeleteAppDataCheckboxState = 1
  ${AndIf} $UpdateMode <> 1
    ${If} $ForUser = 1
      SetShellVarContext current
      RmDir /r "$LOCALAPPDATA\AgentNexus"
    ${Else}
      SetShellVarContext all
      RmDir /r "$APPDATA\AgentNexus"
    ${EndIf}
  ${EndIf}
!macroend
