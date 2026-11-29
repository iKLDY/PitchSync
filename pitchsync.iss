; PitchSync installer  -  by KLDY
; Compiled automatically by build_exe.py with Inno Setup 6 (https://jrsoftware.org/isinfo.php)

#define AppName "PitchSync"
#define AppVersion "2.1.1"
#define AppPublisher "KLDY"
#define AppExe "PitchSync.exe"

[Setup]
AppId={{8F3C2A1E-5B7D-4E9A-9C1F-2D6B8A4E7C31}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion} by {#AppPublisher}
AppPublisher={#AppPublisher}
AppComments=Pitch-perfect audio sync for 4K football
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=.
OutputBaseFilename=PitchSync_Installer
SetupIconFile=pitchsync.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName} by {#AppPublisher}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
RestartApplications=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
VersionInfoVersion={#AppVersion}
VersionInfoCompany={#AppPublisher}
VersionInfoDescription={#AppName} Setup

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "dist\PitchSync\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; Comment: "PitchSync by KLDY"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon; Comment: "PitchSync by KLDY"

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
; after a silent auto-update, open PitchSync again
Filename: "{app}\{#AppExe}"; Flags: nowait; Check: WizardSilent
