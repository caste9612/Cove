; Cove — Inno Setup installer
; Compila con: ISCC.exe /DAppVersion=0.1.0 cove.iss
; (o tramite: python tools\build.py --installer)

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

#define AppName "Cove"
#define AppPublisher "Antonio Castellucci"
#define AppURL "https://github.com/caste9612/Cove"
#define AppExeName "Cove.exe"

[Setup]
; GUID statico — non cambiarlo, identifica installazioni precedenti per upgrade
AppId={{A2C2E1F8-6F0B-4B5E-9B7F-C9D3A0E1F2B4}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}
AppUpdatesURL={#AppURL}/releases
; Solo per l'utente corrente, senza amministratore: Cove scrive config.json,
; cove.log e i download nella sua cartella, che in Program Files non sarebbe
; scrivibile. Per questo niente PrivilegesRequiredOverridesAllowed.
PrivilegesRequired=lowest
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
AllowNoIcons=yes
LicenseFile=
OutputDir=dist
OutputBaseFilename=Cove-Setup-{#AppVersion}
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
CloseApplications=yes
RestartApplications=no
; Mutex creato da app.py (InstanceGuard): Setup e disinstallazione chiedono
; di chiudere Cove se è in esecuzione
AppMutex=CoveAppMutex
WizardImageStretch=no
ShowLanguageDialog=no

[Languages]
Name: "italian"; MessagesFile: "compiler:Languages\Italian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "startupicon"; Description: "Avvia Cove all'accesso a Windows"; GroupDescription: "Avvio:"; Flags: unchecked

[InstallDelete]
; Negli aggiornamenti il runtime si sostituisce per intero: file di versioni
; precedenti di PySide6 o yt-dlp rimasti accanto ai nuovi possono rompere l'app.
Type: filesandordirs; Name: "{app}\runtime"

[Files]
Source: "dist\Cove\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
; AppUserModelID uguale a APP_ID in app.py: Windows usa nome e icona di questo
; collegamento per il riquadro multimediale e le notifiche di Cove
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; AppUserModelID: "Cove"
Name: "{group}\Disinstalla {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; AppUserModelID: "Cove"; Tasks: desktopicon
Name: "{userstartup}\{#AppName}"; Filename: "{app}\{#AppExeName}"; AppUserModelID: "Cove"; Tasks: startupicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Avvia {#AppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Lascia in piedi config.json e audio/ scaricati dall'utente.
; Eliminiamo solo i file generati dall'app stessa: le cache __pycache__ (anche
; quelle che Python crea dentro runtime\), le versioni di yt-dlp scaricate da
; PyPI, le versioni 3D dei suoni (si rifanno dagli originali) e il log.
Type: filesandordirs; Name: "{app}\__pycache__"
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\ytdlp"
Type: filesandordirs; Name: "{app}d"
Type: files; Name: "{app}\cove.log"
