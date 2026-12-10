; Agent Nexus installer hooks (docs/design.md section 9.7).
;
; Two ways to install (installMode "both"):
;
; * 仅为我安装 (CurrentUser): the window runs the core itself from %LOCALAPPDATA%\AgentNexus.
;   Before files are replaced or removed, the running manager, its plugins and the desktop shell
;   are stopped with the same clean-stop flow the updater uses (`--shutdown-manager`, 9.3).
; * 为所有用户安装 (AllUsers, administrator): the core is the Windows service AgentNexus
;   (LocalSystem) with its root in %ProgramData%\AgentNexus -- the same split as the Ubuntu
;   package. `--setup-system` moves a per-user root there once, prepares the runtime and
;   (re)starts the service; the window is a per-user viewer started at logon.
;
; The data root is kept unless the user ticks the uninstaller's "delete application data".

; This file is included before MultiUser.nsh: an existing per-user installation (which has no
; install-mode registry value) stays per-user when the in-app updater runs the installer passively.
; The all-users core updates itself with an explicit /AllUsers (agent_nexus/linux_update.py).
!define MULTIUSER_INSTALLMODE_DEFAULT_CURRENTUSER
!include WinMessages.nsh  ; WM_SETTINGCHANGE: open Explorer windows pick up the PATH that --install-cli changed
!include LogicLib.nsh     ; .onInstFailed below is compiled here, before the template's own includes are used

; 1 once ANX_STOP_SYSTEM stopped the service: a failed install starts it again (.onInstFailed).
Var AnxServiceStopped

!macro ANX_SHUTDOWN_MANAGER
  IfFileExists "$INSTDIR\agent-nexus.exe" 0 +3
    DetailPrint "Stopping Agent Nexus..."
    ExecWait '"$INSTDIR\agent-nexus.exe" --shutdown-manager --timeout 20'
!macroend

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

; An install that fails after the pre-install step stopped the service (files in use, disk full)
; leaves the old version in place: start its service again rather than leave the machine without a
; core. Only when this installer stopped it (never for a per-user install).
Function .onInstFailed
  ${If} $AnxServiceStopped == 1
    !insertmacro ANX_START_SYSTEM
  ${EndIf}
FunctionEnd

!macro NSIS_HOOK_PREINSTALL
  ${If} $MultiUser.InstallMode == "AllUsers"
    !insertmacro ANX_STOP_SYSTEM
  ${Else}
    !insertmacro ANX_SHUTDOWN_MANAGER
  ${EndIf}
!macroend

; Unpack the frozen runtime (runtime\<tag>\core\anx.exe and the frozen builtins: no Python environment is
; built and nothing is downloaded) and run its core's self-check, so the first start after an install or update
; needs no preparation (9.7).
!macro NSIS_HOOK_POSTINSTALL
  ${If} $MultiUser.InstallMode == "AllUsers"
    DetailPrint "正在设置 Agent Nexus 系统服务（迁移数据、准备运行环境），请稍候..."
    nsExec::ExecToLog '"$INSTDIR\agent-nexus.exe" --setup-system'
    Pop $0
    ${If} $0 != 0
      DetailPrint "系统服务没有设置好（$0，详见 %ProgramData%\AgentNexus\.anx\logs\setup-system.log）：请以管理员身份运行 agent-nexus.exe --setup-system"
    ${EndIf}
    ; Whatever --setup-system reported, the service the pre-install step stopped runs again (it
    ; starts the service itself on success, and even after most failures; this covers the rest).
    !insertmacro ANX_START_SYSTEM
  ${Else}
    DetailPrint "正在解压运行组件，请稍候..."
    nsExec::ExecToLog '"$INSTDIR\agent-nexus.exe" --prepare-runtime'
    Pop $0
    ${If} $0 != 0
      DetailPrint "运行组件未能全部解压好（$0），首次打开 Agent Nexus 时会自动补全。"
    ${EndIf}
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
  ${If} $MultiUser.InstallMode == "AllUsers"
    ${If} $UpdateMode <> 1
      DetailPrint "Removing the Agent Nexus service..."
      nsExec::Exec '"$INSTDIR\agent-nexus.exe" --remove-system'
      Pop $0
    ${EndIf}
    !insertmacro ANX_STOP_SYSTEM
  ${Else}
    ; The inbound rule 设置 › 允许 P2P 通过防火墙 added (or Windows' own dialog) names
    ; %LOCALAPPDATA%\AgentNexus\tools\p2p\muxi-p2p-agent.exe, a path this user can write, and the data root
    ; outlives the uninstall: offered for deletion (UAC) only when such a rule exists, and never in a
    ; silent run (--setup-system deletes them when it retires a per-user install; firewall.rs).
    ${If} $UpdateMode <> 1
    ${AndIfNot} ${Silent}
    ${AndIf} ${FileExists} "$INSTDIR\agent-nexus.exe"
      nsExec::Exec '"$INSTDIR\agent-nexus.exe" --has-firewall-rule --root "$LOCALAPPDATA\AgentNexus"'
      Pop $0
      ${If} $0 == 0
      ${AndIf} ${Cmd} `MessageBox MB_YESNO|MB_ICONQUESTION "删除 Agent Nexus 的 P2P 防火墙规则？$\r$\n需要管理员授权；保留的话，以后放在原路径的程序仍能接收入站连接。" IDYES`
        ExecShellWait "runas" "$INSTDIR\agent-nexus.exe" '--remove-firewall --root "$LOCALAPPDATA\AgentNexus"' SW_HIDE
      ${EndIf}
    ${EndIf}
    !insertmacro ANX_SHUTDOWN_MANAGER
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
    ; the per-user copy of the P2P agent (the stable path its firewall rule names; firewall.rs)
    ${If} $MultiUser.InstallMode != "AllUsers"
      RMDir /r "$LOCALAPPDATA\AgentNexus\tools\p2p"
    ${EndIf}
  ${EndIf}
  ${If} $DeleteAppDataCheckboxState = 1
  ${AndIf} $UpdateMode <> 1
    ${If} $MultiUser.InstallMode == "AllUsers"
      SetShellVarContext all
      RmDir /r "$APPDATA\AgentNexus"
    ${Else}
      SetShellVarContext current
      RmDir /r "$LOCALAPPDATA\AgentNexus"
    ${EndIf}
  ${EndIf}
!macroend
