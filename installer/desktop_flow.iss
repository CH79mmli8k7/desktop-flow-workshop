#define MyAppName "桌面流程工坊"
#define MyAppVersion "3.0.27"
#define MyAppExeName "DesktopFlowWorkshop.exe"

[Setup]
AppId={{B0B15A2B-4747-467A-B352-C7E97F34DE61}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
DefaultDirName={autopf}\DesktopFlowWorkshop
DefaultGroupName={#MyAppName}
OutputDir=..\dist\installer
OutputBaseFilename=桌面流程工坊_主副电脑安装包_{#MyAppVersion}
SetupIconFile=..\assets\app_icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/max
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
MinVersion=10.0.17763
WizardStyle=modern

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "main"; Description: "安装为主电脑（数据库、管理并可参与执行）"; Flags: exclusive
Name: "secondary"; Description: "安装为副电脑（连接主电脑并领取任务）"; Flags: exclusive unchecked

[Files]
Source: "upgrade.ps1"; Flags: dontcopy
Source: "..\dist\package\DesktopFlowWorkshop\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动{#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\cleanup.ps1"""; Flags: runhidden waituntilterminated; RunOnceId: "DesktopFlowCleanup"

[Code]
var
  ExistingRole: String;
  RestartCoordinator: Boolean;

procedure InitializeWizard();
var
  PreviousTasks: String;
begin
  if RegQueryStringValue(HKLM64, 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{B0B15A2B-4747-467A-B352-C7E97F34DE61}_is1',
      'Inno Setup: Selected Tasks', PreviousTasks) then
  begin
    if PreviousTasks = 'main' then ExistingRole := 'Main'
    else if PreviousTasks = 'secondary' then ExistingRole := 'Secondary';
    if ExistingRole <> '' then WizardSelectTasks(PreviousTasks);
  end;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := (ExistingRole <> '') and (PageID = wpSelectTasks);
end;

function GetRole(Param: String): String;
begin
  if ExistingRole <> '' then
    Result := ExistingRole
  else if WizardIsTaskSelected('main') then
    Result := 'Main'
  else
    Result := 'Secondary';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Params: String;
  ResultCode: Integer;
begin
  Result := '';
  ExtractTemporaryFile('upgrade.ps1');
  Params := '-NoProfile -ExecutionPolicy Bypass -File "' + ExpandConstant('{tmp}\upgrade.ps1') +
    '" -Role ' + GetRole('') + ' -CheckOnly';
  if ExistingRole <> '' then Params := Params + ' -Upgrade';
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Params, '', SW_HIDE,
      ewWaitUntilTerminated, ResultCode) or (ResultCode <> 0) then
    Result := '升级检查失败。请使用原 Windows 账户，核对原安装角色、数据库配置和协同证书。程序文件尚未替换。';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
  Params: String;
begin
  if (CurStep = ssInstall) and (GetRole('') = 'Main') then
    RestartCoordinator := Exec(ExpandConstant('{sys}\schtasks.exe'), '/End /TN DesktopFlowCoordinator', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) and (ResultCode = 0);
  if CurStep = ssPostInstall then
  begin
    WizardForm.StatusLabel.Caption := '正在自动配置本机角色、数据库和网络…';
    Params := '-NoProfile -ExecutionPolicy Bypass -File "' + ExpandConstant('{app}\installer\setup.ps1') +
      '" -Role ' + GetRole('') + ' -AppDir "' + ExpandConstant('{app}') + '"';
    if ExistingRole <> '' then Params := Params + ' -Upgrade';
    if (not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Params, '', SW_HIDE,
      ewWaitUntilTerminated, ResultCode)) or (ResultCode <> 0) then
      RaiseException('自动配置失败，安装无法继续。错误日志：' +
        ExpandConstant('{commonappdata}\DesktopFlowWorkshop\installation.log'));
    RestartCoordinator := False;
  end;
end;

procedure DeinitializeSetup();
var
  ResultCode: Integer;
begin
  if RestartCoordinator then
    Exec(ExpandConstant('{sys}\schtasks.exe'), '/Run /TN DesktopFlowCoordinator', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;
