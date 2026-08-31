; AiInspection_Setup.iss - 王大人 7/6 09:57 拍板, 用 Inno Setup 封装 installer_ui.exe
; 业界标准, 免费, 双击 .iss → 编译 → 生成 AiInspection_Setup.exe

[Setup]
AppName=AI 视频智能巡检系统安装器
AppVersion=2.5.10
AppPublisher=俊启智能
AppPublisherURL=https://www.feishu.cn
AppCopyright=Copyright (C) 2026
DefaultDirName={autopf}\AiInspection
DefaultGroupName=AI 视频智能巡检
OutputBaseFilename=AiInspection_Setup_v2.5.10
Compression=lzma2/ultra64
SolidCompression=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\installer_ui.exe
UninstallDisplayName=AI 视频智能巡检系统安装器
SetupIconFile=installer_ui.exe
; UAC 提权 (王大人 7/3 14:25 拍板: manifest requireAdministrator)
PrivilegesRequiredOverridesAllowed=dialog

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checked

[Files]
; 主 EXE (PyInstaller 封装的 installer_ui.exe)
Source: "installer_ui.exe"; DestDir: "{app}"; Flags: ignoreversion
; installer 其他依赖 (如果有)
Source: "_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
; 业务包 (王大人 EXE 旁边, 也可网络下载)
Source: "ai_inspection_20260701_final_full.tar.gz"; DestDir: "{app}"; Flags: ignoreversion; Check: ShouldIncludeBusinessPackage

[Dirs]
; 安装目录 (王大人默认 D:\AiInstallation, 可改)
Name: "{app}"; Permissions: users-modify

[Icons]
; 桌面快捷方式
Name: "{autodesktop}\AI 视频智能巡检安装器"; Filename: "{app}\installer_ui.exe"; Tasks: desktopicon
; 开始菜单快捷方式
Name: "{group}\AI 视频智能巡检安装器"; Filename: "{app}\installer_ui.exe"
Name: "{group}\{cm:UninstallProgram,AI 视频智能巡检安装器}"; Filename: "{uninstallexe}"

[Run]
; 安装完成后可选择启动安装器
Filename: "{app}\installer_ui.exe"; Description: "{cm:LaunchProgram,AI 视频智能巡检安装器}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 卸载时清理日志和截图
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{app}\screenshots"
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\ffmpeg"

[Code]
function ShouldIncludeBusinessPackage(): Boolean;
begin
  // 如果 EXE 旁边有业务包, 就打包进去
  Result := FileExists(ExpandConstant('{src}\ai_inspection_20260701_final_full.tar.gz'));
end;

function InitializeSetup: Boolean;
begin
  // UAC 提权提示
  Result := True;
end;
