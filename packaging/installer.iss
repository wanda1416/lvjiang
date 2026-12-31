; Inno Setup 脚本 — 律匠 Windows 安装包
; 构建: iscc packaging\installer.iss /DAppVersion=X.Y.Z
; 前提: package.bat 已完成 PyInstaller onedir 构建 + 依赖拷贝

#define MyAppName "律匠"
#define MyAppExeName "lvjiang.exe"
#define MyAppPublisher "lvjiang"
#define MyAppURL "https://github.com/wanda1416/lvjiang"

[Setup]
AppId={{A1B2C3D4-E5F6-7890-ABCD-EF1234567890}
AppName={#MyAppName}
#ifndef AppVersion
  #error AppVersion must be defined (pass /DAppVersion=X.Y.Z)
#endif
AppVersion={#AppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}

; 默认安装到当前用户目录（不强制 Program Files，因应用需运行时写入 config/local）
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
; 只提供当前用户安装：应用把 config/system、config/updates、config/session、logs
; 都写在安装目录里，装到 Program Files 后普通用户无法写入，在线配置与历史会失效。
; 因此不开 PrivilegesRequiredOverridesAllowed。
; 产物是 x64（PyInstaller onedir）：32 位系统在安装前就拒绝；x64compatible 允许
; ARM64 Windows 通过 x64 模拟安装（Inno 6.3+ 的标识，CI 的 windows-2022 为 6.7）。
ArchitecturesAllowed=x64compatible

; 输出
OutputDir=..\dist
OutputBaseFilename=lvjiang-v{#AppVersion}-win64-setup
Compression=lzma2/ultra64
SolidCompression=yes
; 安装包自身的图标，与 exe 同源（src/lvjiang/assets/icon.ico）
SetupIconFile=..\src\lvjiang\assets\icon.ico

; UI
WizardStyle=modern
PrivilegesRequired=lowest

; 卸载
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[InstallDelete]
; 覆盖安装前清空随包分发的两个目录，Inno 只覆盖同名文件、不会删除新包里已经
; 消失的文件。不清理的话上游删除或移动过的内容会永远留在用户机器上：
; `.wf` 换个目录就变成两份同 id 脚本（一份生效一份幽灵），被删掉的场景、布局、
; 参照图继续以旧内容加载，换依赖后的旧 .pyd/.dll 也会残留在 _internal 里。
;
; config/local 是用户自己的覆盖，config/session 与 data/capture 是运行数据，
; 都不能删除。
Type: filesandordirs; Name: "{app}\config\system"
; 界面词表同属随包官方内容，`config/i18n` 没有 local 覆盖层（`get_config_i18n_dir`
; 只读这一处）：删掉的语种或模块不能留在用户机器上继续被加载。
Type: filesandordirs; Name: "{app}\config\i18n"
; 随包预置插件只读种子目录：覆盖安装前刷新，绝不触碰用户可写的 {app}\plugins\（保留热更新与自装插件）。
Type: filesandordirs; Name: "{app}\data\plugins_seed"
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\agent"
Type: filesandordirs; Name: "{app}\docs\10-game"
Type: filesandordirs; Name: "{app}\docs\30-architecture"
Type: filesandordirs; Name: "{app}\docs\60-userguide"
; 程序自带文档层（DOCUMENT_DIRECTORIES）：覆盖安装前清空，避免上游移动或
; 删除过的文档残留用户机器。docs/config 等用户数据不在其列，不受影响。
Type: filesandordirs; Name: "{app}\docs\60-guide"
Type: filesandordirs; Name: "{app}\docs\10-domain"
Type: filesandordirs; Name: "{app}\docs\30-design"
Type: filesandordirs; Name: "{app}\docs\40-reference"
Type: filesandordirs; Name: "{app}\docs\70-agent"
; 在线配置的下载缓存与预置副本，全部可重建：r0.zip 由客户端从 config/system
; 重新打包，公开/会员归档按修订号重新下载，state.json 只是本地进度。重装一律
; 不沿用上一版的 updates（此前每个版本留一份，累积到上百 MB）。
Type: filesandordirs; Name: "{app}\config\updates"
; 老版本迁移清理：0.16.5 起废除本地预置基底身份文件（config/session 保持纯用户运行态）。
; 安装器严守不触碰 config/session 的红线，只清理早期版本遗留的 config/system-baseline.json；
; 老版本残留的 config/session/baseline.json 已被运行时忽略，无副作用。
Type: files; Name: "{app}\config\system-baseline.json"

[Files]
; PyInstaller onedir 产物 + 运行时依赖（config/system, data/adb）
; PyInstaller 创建 dist/lvjiang/ 结构，lvjiang.exe 位于该目录根部
Source: "..\dist\lvjiang\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent
