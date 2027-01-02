; Doc-2-Markdown per-user Windows 11 installer (Inno Setup 6).
;
; Design invariants:
; - Per-user only (PrivilegesRequired=lowest); requires no admin rights or UAC.
; - Installs ONLY to %LOCALAPPDATA%\Programs\Doc-2-Markdown.
; - NEVER pre-creates %LOCALAPPDATA%\Doc-2-Markdown or any subfolder inside it:
;   doc2md creates its own private data folders with owner-only NTFS ACLs on
;   first write and refuses pre-created folders.
; - Checks for Edge WebView2 Runtime, Tesseract OCR, and Python 3.12 without
;   making any silent or unconsented network requests.
; - Uninstaller removes the program folder and shortcuts while leaving
;   %LOCALAPPDATA%\Doc-2-Markdown and all user exports untouched.

#ifndef MyAppVersion
  #define MyAppVersion "3.4.0a3"
#endif
#ifndef MyStageDir
  #error "MyStageDir must be defined by windows/build_windows_installer.ps1"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\dist"
#endif

#define MyAppName "Doc-2-Markdown"
#define MyAppPublisher "LMDS (Internal Firm Tool)"
#define MyAppURL "https://github.com/astevens-lmds/Doc-2-Markdown"

[Setup]
AppId={{8F64D4E5-2C3B-4A7D-9A1C-44D2B7A0E312}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DisableDirPage=yes
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#MyOutputDir}
OutputBaseFilename=Doc-2-Markdown-{#MyAppVersion}-win64-setup
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\Doc2MD.cmd
; Never touch user data directories outside {app}
CreateUninstallRegKey=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &Desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "{#MyStageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\Doc2MD.cmd"; WorkingDir: "{app}"; Comment: "Start Doc-2-Markdown locally (127.0.0.1 only)"
Name: "{userprograms}\{#MyAppName}\{#MyAppName} (Browser Mode)"; Filename: "{app}\Doc2MD.cmd"; Parameters: "--browser"; WorkingDir: "{app}"; Comment: "Start Doc-2-Markdown in your default web browser"
Name: "{userprograms}\{#MyAppName}\Check Prerequisites"; Filename: "powershell.exe"; Parameters: "-NoExit -NoProfile -ExecutionPolicy Bypass -File ""{app}\windows\check_prereqs.ps1"""; WorkingDir: "{app}"; Comment: "Check Python 3.12, Edge WebView2, and Tesseract OCR"
Name: "{userprograms}\{#MyAppName}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{userdesktop}\{#MyAppName}"; Filename: "{app}\Doc2MD.cmd"; WorkingDir: "{app}"; Tasks: desktopicon; Comment: "Start Doc-2-Markdown locally (127.0.0.1 only)"

[Run]
; Both post-install actions are unchecked by default and skipped in silent mode:
; nothing is ever downloaded or executed without explicit user consent.
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\start_windows.ps1"" -SetupModels"; WorkingDir: "{app}"; Description: "Download local Docling OCR and table models (~384 MB from Hugging Face, public weights only)"; Flags: postinstall unchecked skipifsilent
Filename: "{app}\Doc2MD.cmd"; WorkingDir: "{app}"; Description: "Launch {#MyAppName} now"; Flags: postinstall nowait unchecked skipifsilent

[UninstallDelete]
; Remove only launcher/pip-generated environments, caches, and build leftovers.
; Inno Setup removes the files it installed and any resulting empty folders.
; NEVER delete {app} wholesale or touch %LOCALAPPDATA%\Doc-2-Markdown or user exports.
Type: filesandordirs; Name: "{app}\.venv-3.12"
Type: filesandordirs; Name: "{app}\__pycache__"
Type: filesandordirs; Name: "{app}\src\doc2md\__pycache__"
Type: filesandordirs; Name: "{app}\src\doc2md\engine\__pycache__"
Type: filesandordirs; Name: "{app}\src\doc2md\gui\__pycache__"
Type: filesandordirs; Name: "{app}\src\doc2md\lab\__pycache__"
Type: filesandordirs; Name: "{app}\src\doc2md\readers\__pycache__"
Type: filesandordirs; Name: "{app}\build"
Type: filesandordirs; Name: "{app}\src\*.egg-info"
Type: files; Name: "{app}\.doc2md-installed"

[Code]
const
  WebView2Guid = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  WebView2OfficialUrl = 'https://go.microsoft.com/fwlink/p/?LinkId=2124703';
  TesseractOfficialUrl = 'https://github.com/UB-Mannheim/tesseract/wiki';
  PythonOfficialUrl = 'https://www.python.org/downloads/windows/';

var
  PrereqPage: TWizardPage;
  PrereqSummary: TNewStaticText;
  WebView2Check: TNewCheckBox;
  TesseractCheck: TNewCheckBox;
  PythonCheck: TNewCheckBox;

function NormalizeDir(const Raw: string): string;
var
  S: string;
begin
  S := Trim(Raw);
  if (Length(S) >= 2) and (S[1] = '"') and (S[Length(S)] = '"') then
    S := Copy(S, 2, Length(S) - 2);
  if S = '' then
  begin
    Result := '';
    Exit;
  end;
  Result := LowerCase(RemoveBackslashUnlessRoot(ExpandFileName(S)));
end;

function IsAncestorOrEqual(const ParentDir, ChildDir: string): Boolean;
var
  Prefix: string;
begin
  if (ParentDir = '') or (ChildDir = '') then
  begin
    Result := False;
    Exit;
  end;
  if ParentDir = ChildDir then
  begin
    Result := True;
    Exit;
  end;
  if ParentDir[Length(ParentDir)] = '\' then
    Prefix := ParentDir
  else
    Prefix := ParentDir + '\';
  Result := Pos(Prefix, ChildDir) = 1;
end;

function IsForbiddenInstallDir(const CandidateRaw: string; var Reason: string): Boolean;
var
  Candidate, DefaultPrivate, EnvData: string;
begin
  Result := False;
  Reason := '';
  Candidate := NormalizeDir(CandidateRaw);
  if Candidate = '' then
    Exit;

  DefaultPrivate := NormalizeDir(ExpandConstant('{localappdata}') + '\Doc-2-Markdown');
  if IsAncestorOrEqual(DefaultPrivate, Candidate) or IsAncestorOrEqual(Candidate, DefaultPrivate) then
  begin
    Reason := 'Cannot install into, inside, or above Doc-2-Markdown''s private data folder (' + DefaultPrivate + ').';
    Result := True;
    Exit;
  end;

  EnvData := NormalizeDir(GetEnv('DOC2MD_DATA_DIR'));
  if (EnvData <> '') and (IsAncestorOrEqual(EnvData, Candidate) or IsAncestorOrEqual(Candidate, EnvData)) then
  begin
    Reason := 'Cannot install into, inside, or above DOC2MD_DATA_DIR (' + EnvData + ').';
    Result := True;
    Exit;
  end;
end;

function InitializeSetup(): Boolean;
var
  I: Integer;
  Arg, DirArg, Reason: string;
begin
  Result := True;
  for I := 1 to ParamCount do
  begin
    Arg := ParamStr(I);
    if Copy(LowerCase(Arg), 1, 5) = '/dir=' then
    begin
      DirArg := Copy(Arg, 6, Length(Arg));
      if IsForbiddenInstallDir(DirArg, Reason) then
      begin
        SuppressibleMsgBox(Reason, mbCriticalError, MB_OK, IDOK);
        Result := False;
        Exit;
      end;
    end;
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Reason: string;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    if IsForbiddenInstallDir(WizardDirValue, Reason) then
    begin
      SuppressibleMsgBox(Reason, mbCriticalError, MB_OK, IDOK);
      Result := False;
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): string;
var
  Reason: string;
begin
  Result := '';
  if IsForbiddenInstallDir(WizardDirValue, Reason) then
    Result := Reason;
end;

function IsWebView2Installed(): Boolean;
var
  Ver: string;
begin
  Result := False;
  if RegQueryStringValue(HKEY_LOCAL_MACHINE,
      'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\' + WebView2Guid, 'pv', Ver) then
  begin
    if (Ver <> '') and (Ver <> '0.0.0.0') then
    begin
      Result := True;
      Exit;
    end;
  end;
  if RegQueryStringValue(HKEY_CURRENT_USER,
      'Software\Microsoft\EdgeUpdate\Clients\' + WebView2Guid, 'pv', Ver) then
  begin
    if (Ver <> '') and (Ver <> '0.0.0.0') then
    begin
      Result := True;
      Exit;
    end;
  end;
  if RegQueryStringValue(HKEY_LOCAL_MACHINE,
      'SOFTWARE\Microsoft\EdgeUpdate\Clients\' + WebView2Guid, 'pv', Ver) then
  begin
    if (Ver <> '') and (Ver <> '0.0.0.0') then
    begin
      Result := True;
      Exit;
    end;
  end;
end;

function IsTesseractInstalled(): Boolean;
begin
  Result :=
    FileExists(ExpandConstant('{commonpf64}\Tesseract-OCR\tesseract.exe')) or
    FileExists(ExpandConstant('{localappdata}\Programs\Tesseract-OCR\tesseract.exe')) or
    (FileSearch('tesseract.exe', GetEnv('PATH')) <> '');
end;

function IsPython312Installed(): Boolean;
begin
  Result :=
    FileExists(ExpandConstant('{localappdata}\Programs\Python\Python312\python.exe')) or
    FileExists(ExpandConstant('{commonpf64}\Python312\python.exe')) or
    RegKeyExists(HKEY_CURRENT_USER, 'Software\Python\PythonCore\3.12\InstallPath') or
    RegKeyExists(HKEY_LOCAL_MACHINE, 'Software\Python\PythonCore\3.12\InstallPath') or
    (FileSearch('python3.12.exe', GetEnv('PATH')) <> '');
end;

procedure InitializeWizard();
var
  HasWV2, HasTess, HasPy: Boolean;
  Summary: string;
  NextTop: Integer;
begin
  HasWV2 := IsWebView2Installed();
  HasTess := IsTesseractInstalled();
  HasPy := IsPython312Installed();

  PrereqPage := CreateCustomPage(
    wpWelcome,
    'Local Prerequisites (No Automatic Downloads)',
    'Doc-2-Markdown runs strictly on this PC. Nothing is downloaded unless you opt in below.'
  );

  Summary := 'Detected on this PC:' + #13#10 + #13#10;
  if HasPy then
    Summary := Summary + '  [OK] Python 3.12 (64-bit) detected.' + #13#10
  else
    Summary := Summary + '  [Missing] Python 3.12 (64-bit) — required to create the local app environment.' + #13#10;

  if HasWV2 then
    Summary := Summary + '  [OK] Microsoft Edge WebView2 Runtime detected (native window enabled).' + #13#10
  else
    Summary := Summary + '  [Optional] Microsoft Edge WebView2 Runtime not found — used for a native window; without it, Doc-2-Markdown opens in your default browser.' + #13#10;

  if HasTess then
    Summary := Summary + '  [OK] Tesseract OCR detected (local OCR for scanned PDFs).' + #13#10
  else
    Summary := Summary + '  [Recommended] Tesseract OCR not found — used for 100% local OCR on scanned PDFs (select English and Orientation/OSD data when installing).' + #13#10;

  Summary := Summary + #13#10 +
    'This installer never downloads third-party software silently. ' +
    'Check any box below ONLY if you want to open the official installer link after installation:';

  PrereqSummary := TNewStaticText.Create(PrereqPage);
  PrereqSummary.Parent := PrereqPage.Surface;
  PrereqSummary.Left := 0;
  PrereqSummary.Top := 0;
  PrereqSummary.Width := PrereqPage.SurfaceWidth;
  PrereqSummary.WordWrap := True;
  PrereqSummary.AutoSize := True;
  PrereqSummary.Caption := Summary;

  NextTop := PrereqSummary.Top + PrereqSummary.Height + ScaleY(12);

  PythonCheck := TNewCheckBox.Create(PrereqPage);
  PythonCheck.Parent := PrereqPage.Surface;
  PythonCheck.Left := 0;
  PythonCheck.Top := NextTop;
  PythonCheck.Width := PrereqPage.SurfaceWidth;
  PythonCheck.Caption := 'Open official Python 3.12 (64-bit) download page (python.org)';
  PythonCheck.Checked := False;
  PythonCheck.Visible := not HasPy;
  if not HasPy then
    NextTop := NextTop + ScaleY(24);

  WebView2Check := TNewCheckBox.Create(PrereqPage);
  WebView2Check.Parent := PrereqPage.Surface;
  WebView2Check.Left := 0;
  WebView2Check.Top := NextTop;
  WebView2Check.Width := PrereqPage.SurfaceWidth;
  WebView2Check.Caption := 'Open official Microsoft Edge WebView2 Runtime installer (go.microsoft.com)';
  WebView2Check.Checked := False;
  WebView2Check.Visible := not HasWV2;
  if not HasWV2 then
    NextTop := NextTop + ScaleY(24);

  TesseractCheck := TNewCheckBox.Create(PrereqPage);
  TesseractCheck.Parent := PrereqPage.Surface;
  TesseractCheck.Left := 0;
  TesseractCheck.Top := NextTop;
  TesseractCheck.Width := PrereqPage.SurfaceWidth;
  TesseractCheck.Caption := 'Open official UB-Mannheim Tesseract OCR installer page (github.com/UB-Mannheim)';
  TesseractCheck.Checked := False;
  TesseractCheck.Visible := not HasTess;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ErrorCode: Integer;
begin
  if (CurStep = ssPostInstall) and (not WizardSilent()) then
  begin
    if PythonCheck.Visible and PythonCheck.Checked then
      ShellExec('open', PythonOfficialUrl, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
    if WebView2Check.Visible and WebView2Check.Checked then
      ShellExec('open', WebView2OfficialUrl, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
    if TesseractCheck.Visible and TesseractCheck.Checked then
      ShellExec('open', TesseractOfficialUrl, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
  end;
end;
