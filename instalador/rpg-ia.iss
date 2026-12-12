; Instalador do RPG Local (Inno Setup 6). Gere com instalador\construir.bat
; O programa vai para a pasta do usuario (sem pedir administrador); saves e config.json ficam em Documentos\RPG-IA.
#define AppName "RPG Local"
#define AppVer "1.0"

[Setup]
AppId={{6F2C9C1E-4B7A-4E0B-9D2F-52A6C1B0E7A1}
AppName={#AppName}
AppVersion={#AppVer}
AppPublisher=RPG-IA
DefaultDirName={localappdata}\Programs\RPG-IA
DefaultGroupName={#AppName}
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputDir=Output
OutputBaseFilename=RPG-IA-Setup
SetupIconFile=rpg.ico
UninstallDisplayIcon={app}\RPG-IA.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "pt"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "Criar atalho na área de trabalho"; GroupDescription: "Atalhos:"

[Files]
Source: "..\dist\RPG-IA.exe"; DestDir: "{app}"; Flags: ignoreversion

[Dirs]
Name: "{userdocs}\RPG-IA"; Flags: uninsneveruninstall

[Icons]
Name: "{userprograms}\{#AppName}"; Filename: "{app}\RPG-IA.exe"
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\RPG-IA.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\RPG-IA.exe"; Description: "Abrir o {#AppName} agora"; Flags: nowait postinstall skipifsilent
