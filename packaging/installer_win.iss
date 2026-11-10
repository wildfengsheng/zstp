; zstp 报告工作台 · Windows 安装程序（Inno Setup 6）
; 用法：在 Windows 上先 pyinstaller packaging\zstp.spec --clean --noconfirm，
; 再用 Inno Setup 编译本脚本 → 输出 dist\zstp-setup.exe

#define AppName "zstp 报告工作台"
#define AppVersion "0.1.0"
#define AppExe "zstp.exe"

[Setup]
AppId={{7E3A9C21-5F4B-4E2D-9A1C-000000000001}
AppName={#AppName}
AppVersion={#AppVersion}
DefaultDirName={autopf}\zstp
DefaultGroupName={#AppName}
OutputDir=..\dist
OutputBaseFilename=zstp-setup
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; 数据（配置/产物）放 %USERPROFILE%\.zstp，卸载默认保留
UninstallDisplayName={#AppName}

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
Source: "..\dist\zstp\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\卸载 {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
; 安装完可选直接启动
Filename: "{app}\{#AppExe}"; Description: "启动 {#AppName}"; Flags: nowait postinstall skipifsilent
