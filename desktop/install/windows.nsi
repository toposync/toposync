Unicode true
!include "MUI2.nsh"
!include "x64.nsh"
!include "${PAYLOAD}/channel.nsh"
!if "${CHANNEL}" != "${EXPECTED_CHANNEL}"
!error "Desktop channel mismatch"
!endif
Name "Toposync ${CHANNEL}"
OutFile "${OUTPUT}"
RequestExecutionLevel user
SetCompressor /SOLID zlib
!define KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Toposync${CHANNEL}"
!define ROOT "$LOCALAPPDATA\Programs\Toposync${CHANNEL}"
!define LINK "$SMPROGRAMS\Toposync ${CHANNEL}.lnk"
!define MUI_ICON "${PAYLOAD}\icon.ico"
!define MUI_UNICON "${PAYLOAD}\icon.ico"
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "PortugueseBR"

!macro guard
  SetShellVarContext current
  StrCpy $INSTDIR "${ROOT}"
  IfFileExists "$LOCALAPPDATA\Toposync\${CHANNEL}\controller.lock" 0 +3
    MessageBox MB_OK "Encerre o Toposync ${CHANNEL}. / Quit Toposync ${CHANNEL}."
    Abort
!macroend

Section
  ${IfNot} ${RunningX64}
    Abort
  ${EndIf}
  !insertmacro guard
  CreateDirectory "$INSTDIR"
  ClearErrors
  GetTempFileName $0 "$INSTDIR"
  IfErrors fail
  Delete "$0"
  SetOutPath "$0"
  File /r "${PAYLOAD}\*"
  IfErrors fail
  ExecWait '"$0\python\pythonw.exe" -I -B -m toposync_desktop.check' $1
  IfErrors fail
  StrCmp $1 0 0 fail
  WriteUninstaller "$INSTDIR\Remove.exe"
  CreateShortCut "${LINK}.new.lnk" "$0\python\pythonw.exe" "-I -B -m toposync_desktop.app" "$0\icon.ico"
  IfErrors fail
  System::Call 'kernel32::MoveFileExW(w "${LINK}.new.lnk", w "${LINK}", i 1) i.r1'
  StrCmp $1 0 fail
  WriteRegStr HKCU "${KEY}" "DisplayName" "Toposync ${CHANNEL}"
  WriteRegStr HKCU "${KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${KEY}" "DisplayIcon" "$0\icon.ico"
  WriteRegStr HKCU "${KEY}" "UninstallString" '"$INSTDIR\Remove.exe"'
  IfSilent done
  ExecShell "open" "${LINK}"
  Goto done
fail:
  SetErrorLevel 1
  Abort "Falha na instalação / Installation failed."
done:
SectionEnd

Section "Uninstall"
  !insertmacro guard
  Delete "${LINK}"
  DeleteRegKey HKCU "${KEY}"
  SetOutPath "$TEMP"
  RMDir /r "$INSTDIR"
SectionEnd
