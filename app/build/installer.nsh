!macro customInstall
  ; Point desktop & Start Menu shortcuts at a versioned .ico file so Windows 10/11 Explorer
  ; never reuses a stale cached icon for the same MyDive.exe,0 path after upgrading.
  IfFileExists "$INSTDIR\resources\app-icon-${VERSION}.ico" 0 _mydive_after_shortcuts
    IfFileExists "$newDesktopLink" 0 +3
      Delete "$newDesktopLink"
      CreateShortCut "$newDesktopLink" "$appExe" "" "$INSTDIR\resources\app-icon-${VERSION}.ico" 0 "" "" "${APP_DESCRIPTION}"
    IfFileExists "$newStartMenuLink" 0 +3
      Delete "$newStartMenuLink"
      CreateShortCut "$newStartMenuLink" "$appExe" "" "$INSTDIR\resources\app-icon-${VERSION}.ico" 0 "" "" "${APP_DESCRIPTION}"
  _mydive_after_shortcuts:
  ; Invalidate shell icon cache for MyDive.exe, desktop shortcut, and Explorer associations.
  System::Call 'shell32.dll::SHChangeNotify(i 0x00002000, i 0x0005, w "$appExe", p 0)'
  System::Call 'shell32.dll::SHChangeNotify(i 0x00002000, i 0x0005, w "$newDesktopLink", p 0)'
  System::Call 'shell32.dll::SHChangeNotify(i 0x08000000, i 0x0000, p 0, p 0)'
  IfFileExists "$WINDIR\Sysnative\ie4uinit.exe" 0 +3
    nsExec::ExecToLog '"$WINDIR\Sysnative\ie4uinit.exe" -show'
    Goto _mydive_icon_done
  IfFileExists "$SYSDIR\ie4uinit.exe" 0 +2
    nsExec::ExecToLog '"$SYSDIR\ie4uinit.exe" -show'
  _mydive_icon_done:
!macroend
