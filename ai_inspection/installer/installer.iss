; -*- coding: utf-8 -*-
; 摄像头智能巡检 v3.0.10 — Inno Setup 安装脚本
; ===================================================
; 角色: 金柱 (全栈开发)
; 日期: 2026-07-01
; 依据: 银柱架构文档 §1.3 (Inno Setup 6.x)
;
; 打包:
;   1. 业务代码 + Python 3.12 embeddable + ffmpeg + NSSM → 一个 EXE
;   2. 双击 EXE → 显示欢迎/许可页 → 用户选安装目录
;   3. 装完弹 "启动安装向导" → 跑 installer_ui.exe (PyQt5 3-Tab GUI)
;   4. 卸载: 停服务 → 删服务 → 删目录 (保留 config/.env)
;
; 编译: iscc installer.iss (Windows 下用 Inno Setup Compiler)

#define MyAppName "摄像头智能巡检"
#define MyAppVersion "3.0.10"
#define MyAppPublisher "俊启智能"
#define MyAppURL "https://miaoda.feishu.cn"
#define MyAppExeName "start.bat"           ; 安装向导的入口 (start.bat 双击启动)
#define MyAppInstallerExe "installer_ui.exe" ; PyQt5 安装向导 EXE

[Setup]
; 注: AppId 是 Inno Setup 用来标识应用的 GUID, 改版本不要动这个
AppId={{8B9F4E2A-1A2B-4C3D-9E5F-7A8B9C0D1E2F}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName=D:\ai_inspection
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; 输出文件名
OutputBaseFilename=ai_inspection_installer_v{#MyAppVersion}
; 安装包设置
Compression=lzma
SolidCompression=yes
; 需要管理员权限 (NSSM 注册服务)
PrivilegesRequired=admin
PrivilegesRequiredOverridesAllowed=dialog
; 卸载图标
UninstallDisplayIcon={app}\assets\icon.ico
UninstallDisplayName={#MyAppName}
; 最小 Win 版本
MinVersion=10.0
; 签名 (无, 上线时再加)
SignTool=
; 协议
LicenseFile=..\LICENSE

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Types]
Name: "full"; Description: "完整安装 (推荐, 含所有组件)"; Flags: iscustom
Name: "compact"; Description: "紧凑安装 (只装业务代码, 假设系统有 Python 3.12)"
Name: "custom"; Description: "自定义"; Flags: iscustom

[Components]
Name: "main"; Description: "摄像头智能巡检主程序"; Types: full compact custom; Flags: fixed
Name: "python"; Description: "Python 3.12 嵌入式 (10MB, 免安装)"; Types: full
Name: "ffmpeg"; Description: "ffmpeg 视频处理"; Types: full compact
Name: "nssm"; Description: "NSSM Windows 服务管理器 (200KB)"; Types: full
Name: "shortcut"; Description: "桌面快捷方式"; Types: full compact
Name: "service"; Description: "注册为 Windows 服务 (24/7 后台)"; Types: full

[Files]
; 业务代码 (从 releases 解压后的目录)
Source: "..\releases\ai_inspection\20260701_final\*"; \
    DestDir: "{app}"; \
    Flags: ignoreversion recursesubdirs createallsubdirs; \
    Components: main; \
    Check: BusinessPkgExists

; 业务代码 (开发模式, 直接从 ai_inspection 目录拷)
Source: "..\main.py"; DestDir: "{app}"; Flags: ignoreversion; Components: main
Source: "..\config.yaml"; DestDir: "{app}"; Flags: ignoreversion; Components: main
Source: "..\requirements.txt"; DestDir: "{app}"; Flags: ignoreversion; Components: main
Source: "..\src\*"; DestDir: "{app}\src"; Flags: recursesubdirs createallsubdirs; Components: main
Source: "..\tests\*"; DestDir: "{app}\tests"; Flags: recursesubdirs createallsubdirs; Components: main
Source: "..\docs\*"; DestDir: "{app}\docs"; Flags: recursesubdirs createallsubdirs; Components: main
Source: "..\reference.md"; DestDir: "{app}"; Flags: ignoreversion; Components: main
Source: "..\DEPLOY.md"; DestDir: "{app}"; Flags: ignoreversion; Components: main
Source: "..\DEPLOY_WINDOWS.md"; DestDir: "{app}"; Flags: ignoreversion; Components: main
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion; Components: main
Source: "..\CHANGELOG.md"; DestDir: "{app}"; Flags: ignoreversion; Components: main

; Python 3.12 embeddable
Source: "deploy\python-3.12-embed-amd64.zip"; \
    DestDir: "{app}\python"; \
    Flags: ignoreversion; \
    Components: python

; ffmpeg (从业务包自带目录拷, 可能在多个地方)
Source: "..\ffmpeg\*"; DestDir: "{app}\ffmpeg"; Flags: recursesubdirs createallsubdirs; Components: ffmpeg
Source: "..\releases\ai_inspection\20260701_final\ffmpeg\*"; \
    DestDir: "{app}\ffmpeg"; \
    Flags: recursesubdirs createallsubdirs; \
    Components: ffmpeg; \
    Check: BusinessPkgExists

; NSSM
Source: "deploy\nssm.exe"; DestDir: "{app}"; Flags: ignoreversion; Components: nssm
Source: "deploy\nssm-2.24\x64\nssm.exe"; DestDir: "{app}"; Flags: ignoreversion; Components: nssm; Check: NssmAltExists

; 安装器自己 (PyQt5 打的 EXE)
Source: "dist\installer_ui.exe"; \
    DestDir: "{app}\installer"; \
    Flags: ignoreversion; \
    Components: main

; 图标
Source: "assets\installer.ico"; DestDir: "{app}\assets"; Flags: ignoreversion; Components: main
Source: "assets\icon.ico"; DestDir: "{app}\assets"; Flags: ignoreversion; Components: main

; 启动脚本 (start.bat 在业务包里, 这里备份一份)
Source: "deploy\start.bat"; DestDir: "{app}"; Flags: ignoreversion; Components: main

[Dirs]
Name: "{app}\logs"; Permissions: users-modify
Name: "{app}\screenshots"; Permissions: users-modify
Name: "{app}\config"

[Icons]
Name: "{commondesktop}\{#MyAppName}"; \
    Filename: "{app}\start.bat"; \
    IconFilename: "{app}\assets\icon.ico"; \
    Comment: "启动摄像头智能巡检"; \
    Components: shortcut
Name: "{commondesktop}\卸载 {#MyAppName}"; \
    Filename: "{uninstallexe}"; \
    IconFilename: "{app}\assets\icon.ico"; \
    Components: shortcut
Name: "{group}\{#MyAppName}\卸载"; Filename: "{uninstallexe}"
Name: "{group}\{#MyAppName}\日志目录"; Filename: "{app}\logs"
Name: "{group}\{#MyAppName}\配置目录"; Filename: "{app}\config"

[Run]
; 装完弹 "是否启动安装向导", 用户点 Yes → 跑 PyQt5 GUI
Filename: "{app}\installer\installer_ui.exe"; \
    Description: "启动安装向导 (3 Tab 填 9 字段)"; \
    Flags: nowait postinstall skipifsilent runascurrentuser; \
    Components: main

; 装完打开 README 给运维看
Filename: "{app}\README.md"; \
    Description: "打开安装说明"; \
    Flags: nowait postinstall skipifsilent shellexec; \
    Components: main

[UninstallRun]
; 卸载时先停 Windows 服务
Filename: "{app}\nssm.exe"; \
    Parameters: "stop AiInspection"; \
    Flags: runhidden; \
    RunOnceId: "StopService"
Filename: "{app}\nssm.exe"; \
    Parameters: "remove AiInspection confirm"; \
    Flags: runhidden; \
    RunOnceId: "RemoveService"

; 清理临时文件 (保留 config/ + .env 给用户)
Filename: "{cmd}"; \
    Parameters: "/C rmdir /S /Q ""{app}\__pycache__"""; \
    Flags: runhidden; \
    RunOnceId: "CleanPycache"
Filename: "{cmd}"; \
    Parameters: "/C rmdir /S /Q ""{app}\.pytest_cache"""; \
    Flags: runhidden; \
    RunOnceId: "CleanPytest"
Filename: "{cmd}"; \
    Parameters: "/C rmdir /S /Q ""{app}\logs\*.out.log"""; \
    Flags: runhidden; \
    RunOnceId: "CleanOldLogs"

[UninstallDelete]
; 卸载时删这些目录
Type: filesandordirs; Name: "{app}\__pycache__"
Type: filesandordirs; Name: "{app}\.pytest_cache"
Type: filesandordirs; Name: "{app}\src\__pycache__"
Type: filesandordirs; Name: "{app}\tests\__pycache__"
Type: filesandordirs; Name: "{app}\venv"
Type: filesandordirs; Name: "{app}\python\Lib\site-packages"
Type: filesandordirs; Name: "{app}\python\Lib\__pycache__"
; 保留:
;   {app}\config  (配置备份)
;   {app}\.env    (用户填的密钥)
;   {app}\screenshots (监控截图)
;   {app}\logs\app.*.log (业务日志)

; 删桌面快捷方式
Type: files; Name: "{commondesktop}\{#MyAppName}.lnk"
Type: files; Name: "{commondesktop}\卸载 {#MyAppName}.lnk"

[Code]
// 业务包存在性检查
function BusinessPkgExists(): Boolean;
begin
  Result := FileExists(ExpandConstant('{src}\..\releases\ai_inspection\20260701_final\main.py'));
end;

// NSSM 备选路径
function NssmAltExists(): Boolean;
begin
  Result := FileExists(ExpandConstant('{src}\deploy\nssm-2.24\x64\nssm.exe'));
end;

// 安装前检查
function InitializeSetup(): Boolean;
begin
  // 检查 Windows 版本
  if not IsWindows10OrLater() then begin
    MsgBox('本安装器需要 Windows 10 或更高版本', mbError, MB_OK);
    Result := False;
  end else begin
    Result := True;
  end;
end;

// 卸载前确认
function InitializeUninstall(): Boolean;
begin
  Result := MsgBox(
    '确定要卸载 {#MyAppName} 吗?' + #13#10 + #13#10 +
    '将保留:' + #13#10 +
    '  - config\  (配置文件备份)' + #13#10 +
    '  - .env     (Fernet 加密密钥)' + #13#10 +
    '  - screenshots\ (监控截图)' + #13#10 +
    '  - logs\app.*.log (业务日志)',
    mbConfirmation, MB_YESNO
  ) = IDYES;
end;
