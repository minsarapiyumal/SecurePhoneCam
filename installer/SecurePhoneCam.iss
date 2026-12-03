; Inno Setup Script for SecurePhoneCam (Windows 10/11 64-bit Production Release)
; - Bundles SecurePhoneCam.exe + SecurePhoneCamDriver.dll + ADB (if present)
; - Silently registers Virtual Camera (NO OBS required)
; - Auto-configures Private-Network-Only Windows Firewall rule (zero popup friction)
; - Uses restartreplace on DLL so updates never show scary "Access is denied" popups

#define MyAppName "SecurePhoneCam"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "SecurePhoneCam"
#define MyAppExeName "SecurePhoneCam.exe"

[Setup]
AppId={{7E3A4C91-8F4B-4D1A-9A2E-5C8B7D1F3E6A}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
OutputDir=..\dist\installer
OutputBaseFilename=SecurePhoneCam-Setup
SetupIconFile=..\desktop\assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\desktop\SecurePhoneCam\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\dist\driver\SecurePhoneCamDriver.dll"; DestDir: "{app}"; Flags: ignoreversion restartreplace uninsrestartdelete
; Optional bundled ADB binaries so end users never have to install Android Platform Tools
Source: "..\dist\adb\*"; DestDir: "{app}\adb"; Flags: ignoreversion skipifsourcedoesntexist

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
; 1. Silently register the standalone Virtual Camera DirectShow DLL
Filename: "{sys}\regsvr32.exe"; Parameters: "/s ""{app}\SecurePhoneCamDriver.dll"""; StatusMsg: "Registering SecurePhoneCam Virtual Camera..."; Flags: runhidden waituntilterminated
; 2. Add Private-Network-Only Windows Firewall rule so Wi-Fi pairing works with zero popups
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""SecurePhoneCam"""; Flags: runhidden nowait
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""SecurePhoneCam"" dir=in action=allow program=""{app}\{#MyAppExeName}"" profile=private enable=yes"; StatusMsg: "Configuring private local-network firewall rule..."; Flags: runhidden nowait
; 3. Launch SecurePhoneCam
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\regsvr32.exe"; Parameters: "/u /s ""{app}\SecurePhoneCamDriver.dll"""; RunOnceId: "UnregisterSecurePhoneCam"; Flags: runhidden waituntilterminated
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""SecurePhoneCam"""; RunOnceId: "RemoveSecurePhoneCamFirewall"; Flags: runhidden nowait
