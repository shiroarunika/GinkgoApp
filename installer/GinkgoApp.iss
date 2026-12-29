#ifndef AppVersion
  #define AppVersion "1.01.3"
#endif
#ifndef BuildTool
  #define BuildTool "nuitka"
#endif
#ifndef AppChannel
  #define AppChannel "stable"
#endif

#if AppChannel == "beta"
  #define ChannelLabel " Beta"
  #define FileSuffix   "_beta"
#else
  #define ChannelLabel ""
  #define FileSuffix   ""
#endif

#ifdef GinkgoBound
  #define AppName "Ginkgo App"
  #define ProfileName "GinkgoApp"
#else
  #define AppName "Ginkgo App Dev"
  #define ProfileName "GinkgoApp-Dev"
#endif
#define AppExe       "GinkgoApp.exe"
#define AppPublisher "Shiro Arunika"
#define AppCopyright "Copyright (C) 2026 Shiro Arunika"

#if BuildTool == "pyinstaller"
  #define SourceDir "..\dist\GinkgoApp"
#else
  #define SourceDir "..\dist_nuitka\main.dist"
#endif

; Prevent packaging a Release (BOUND_BUILD) binary into a Dev installer (or vice versa).
#ifdef GinkgoBound
  #if !FileExists(SourceDir + "\.bound_build")
    #error "SourceDir is not a Release (bound) build. Run 03 Build Nuitka Release.bat first."
  #endif
#else
  #if FileExists(SourceDir + "\.bound_build")
    #error "SourceDir is a Release (bound) build and cannot be packaged as Dev. Run 01 Build Nuitka Dev.bat for Dev, or 06 Sign and Package Release.bat for Release."
  #endif
#endif

[Setup]
; AppId mengenali aplikasi yang sama saat update/uninstall. JANGAN diganti antar versi.
#ifdef GinkgoBound
AppId={{EE638D97-7B4D-4745-9992-7D6DF6CE9C2A}
UsePreviousAppDir=no
DisableDirPage=yes
#else
AppId=GinkgoApp-Dev
DisableDirPage=auto
#endif
AppName={#AppName}
AppVerName={#AppName} {#AppVersion}{#ChannelLabel}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
AppCopyright={#AppCopyright}

VersionInfoVersion={#AppVersion}
VersionInfoTextVersion={#AppVersion}{#ChannelLabel}
VersionInfoProductName={#AppName}
VersionInfoCompany={#AppPublisher}
VersionInfoDescription={#AppName} Setup

DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}{#ChannelLabel}

SetupIconFile=..\assets\icons\icon.ico
OutputDir=..\dist_installer
OutputBaseFilename={#ProfileName}_Setup_{#AppVersion}{#FileSuffix}

Compression=lzma2/ultra64
LZMAUseSeparateProcess=yes
SolidCompression=yes
WizardStyle=modern

MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
CloseApplications=yes
CloseApplicationsFilter={#AppExe},Raw Viewer.exe
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon";         Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "startup";             Description: "Start Ginkgo App automatically when Windows starts"; GroupDescription: "Startup:"
Name: "rawviewer_none";      Description: "No, don't install Raw Viewer"; GroupDescription: "Install Raw Viewer?"; Flags: exclusive
Name: "rawviewer_addon";     Description: "Install as Add-on"; GroupDescription: "Install Raw Viewer?"; Flags: exclusive unchecked
Name: "rawviewer_app_addon"; Description: "Install as application and Add-ons"; GroupDescription: "Install Raw Viewer?"; Flags: exclusive unchecked

[Files]
#ifdef GinkgoBound
Source: "..\build\GinkgoVaultService.exe"; DestDir: "{app}"; Flags: ignoreversion
#endif
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: ".bound_build"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\about.json"; DestDir: "{app}"; Flags: ignoreversion
; Optional Raw Viewer binary installed for Add-on or Application + Add-ons modes.
Source: "..\add-on\Raw Viewer.exe"; DestDir: "{app}\add-on"; Flags: ignoreversion; Tasks: rawviewer_addon or rawviewer_app_addon

[InstallDelete]
; Clean up previous Raw Viewer files/shortcuts if deselected on reinstall.
Type: files; Name: "{app}\add-on\Raw Viewer.exe"; Tasks: rawviewer_none
Type: files; Name: "{autoprograms}\Raw Viewer.lnk"; Tasks: rawviewer_none or rawviewer_addon
Type: files; Name: "{autodesktop}\Raw Viewer.lnk"; Tasks: rawviewer_none or rawviewer_addon

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}";  Filename: "{app}\{#AppExe}"; Tasks: desktopicon
Name: "{autoprograms}\Raw Viewer"; Filename: "{app}\add-on\Raw Viewer.exe"; Tasks: rawviewer_app_addon
Name: "{autodesktop}\Raw Viewer";  Filename: "{app}\add-on\Raw Viewer.exe"; Tasks: desktopicon and rawviewer_app_addon

[Registry]
; Matches the Settings "Launch application at startup" switch (HKCU\...\Run).
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#ProfileName}"; ValueData: """{app}\{#AppExe}"""; Tasks: startup
; Register Raw Viewer in App Paths when installed as a standalone application.
Root: HKA; Subkey: "Software\Microsoft\Windows\CurrentVersion\App Paths\Raw Viewer.exe"; ValueType: string; ValueName: ""; ValueData: "{app}\add-on\Raw Viewer.exe"; Flags: uninsdeletekey; Tasks: rawviewer_app_addon
Root: HKA; Subkey: "Software\Microsoft\Windows\CurrentVersion\App Paths\Raw Viewer.exe"; ValueType: string; ValueName: "Path"; ValueData: "{app}\add-on"; Flags: uninsdeletekey; Tasks: rawviewer_app_addon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[Code]
const
  RunKey      = 'Software\Microsoft\Windows\CurrentVersion\Run';
  ApprovedKey = 'Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run';

#ifdef GinkgoBound
function VaultCommand(Args: string): Integer;
var
  ExitStatus: Integer;
begin
  Result := -1;
  if Exec(ExpandConstant('{sys}\sc.exe'), Args, '', SW_HIDE, ewWaitUntilTerminated, ExitStatus) then
    Result := ExitStatus;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := '';
  if CompareText(ExpandConstant('{app}'), ExpandConstant('{autopf}\{#AppName}')) <> 0 then
  begin
    Result := 'The signed client and service require the protected Program Files directory.';
    exit;
  end;
  Code := VaultCommand('stop GinkgoVault');
  if (Code <> 0) and (Code <> 1060) and (Code <> 1062) then
    Result := 'Could not stop the existing Ginkgo vault service.';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Action, Args: string;
begin
  if CurStep = ssPostInstall then
  begin
    Action := 'config';
    if VaultCommand('query GinkgoVault') = 1060 then Action := 'create';
    Args := Action + ' GinkgoVault type= own start= auto obj= "NT AUTHORITY\LocalService" ' +
      'binPath= "\"' + ExpandConstant('{app}\GinkgoVaultService.exe') + '\""';
    if VaultCommand(Args) <> 0 then RaiseException('Vault service configuration failed.');
    if VaultCommand('start GinkgoVault') <> 0 then RaiseException('Vault service startup failed.');
  end;
end;
#endif

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir, LocalDir: string;
  ResultCode: Integer;
begin
  if CurUninstallStep = usUninstall then
  begin
#ifdef GinkgoBound
    VaultCommand('stop GinkgoVault');
    VaultCommand('delete GinkgoVault');
#endif
    { Entri startup bisa dibuat installer ATAU saklar di Settings: bersihkan keduanya. }
    RegDeleteValue(HKCU, RunKey, '{#ProfileName}');
    RegDeleteValue(HKCU, ApprovedKey, '{#ProfileName}');

    { Menu klik kanan Explorer (saklar "Show copy folder link in explorer"): entri klasik + nilai DLL. }
    RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Classes\Directory\shell\GinkgoCopyLink');
    RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Classes\Directory\Background\shell\GinkgoCopyLink');
    RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Classes\Drive\shell\GinkgoCopyLink');
    RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Classes\*\shell\GinkgoCopyLink');
    RegDeleteKeyIncludingSubkeys(HKCU, 'Software\GinkgoApp\ExplorerMenu');

    { Paket menu konteks Windows 11 milik user yang menjalankan uninstall. }
    Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
         '-NoProfile -ExecutionPolicy Bypass -Command "Get-AppxPackage -Name GinkgoApp.ExplorerMenu | Remove-AppxPackage"',
         '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end
  else if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{userappdata}\{#ProfileName}');
    LocalDir := ExpandConstant('{localappdata}\{#ProfileName}');
    if (DirExists(DataDir) or DirExists(LocalDir)) and (not UninstallSilent) then
    begin
      if MsgBox('Delete your Ginkgo App data?' + #13#10 + #13#10 +
                'This removes your chat history, contacts, and encryption identity from:' + #13#10 +
                DataDir + #13#10 + LocalDir + #13#10 + #13#10 +
                'This cannot be undone. Files you received (Documents\GinkgoApp) are never deleted.',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      begin
        DelTree(DataDir, True, True, True);
        DelTree(LocalDir, True, True, True);
      end;
    end;
  end;
end;
