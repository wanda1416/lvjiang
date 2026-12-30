@echo off
cd /d "%~dp0.."
rem One-click package: PyInstaller onedir -> dist/lvjiang/ + zip + installer
rem See packaging/lvjiang.spec and packaging/launcher.py for details
rem Can be called from project root: packaging\package.bat
rem Requires: Inno Setup 6+ (iscc.exe in PATH or default install location)

rem --- Version injection ---
rem Read version from pyproject.toml and write to _version.py
python packaging\inject_version.py
if errorlevel 1 (
    echo [package] Version injection failed
    exit /b 1
)

rem Extract version from pyproject.toml for Inno Setup
for /f "tokens=*" %%i in ('python -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])"') do set APP_VERSION=%%i
if not defined APP_VERSION (
    echo [package] Failed to read version from pyproject.toml
    exit /b 1
)
echo [package] Version: %APP_VERSION%

if exist dist\lvjiang rmdir /s /q dist\lvjiang

rem PyInstaller: inject pyinstaller via uv at build time
uv run --with pyinstaller pyinstaller packaging\lvjiang.spec --noconfirm
if errorlevel 1 (
    echo [package] PyInstaller build failed
    exit /b 1
)

rem Copy factory config and adb next to exe
rem PyInstaller creates dist/lvjiang/ with lvjiang.exe at the root
rem Use the same canonical system tree and r0 identity as Android.
uv run python scripts\ci\build_system_baseline.py dist\lvjiang\config
if errorlevel 1 exit /b 1
rem UI translations ship next to config/system: available_languages() scans
rem config\i18n\*.yaml for meta.display_name, so a missing directory silently
rem degrades the language picker to Chinese only (0.15.11 shipped without it).
xcopy /e /i /y config\i18n dist\lvjiang\config\i18n >nul
if errorlevel 1 exit /b 1
rem Pre-install official public Yysls plugins from submodule as hot-updatable managed seeds
if exist plugins\yysls-plugins (
    uv run python packaging\preinstall_plugins.py --source plugins\yysls-plugins --output dist\lvjiang\data\plugins_seed --git-url https://github.com/wanda1416/yysls-plugins.git --include yysls,yysls_tuning,yysls_story,yysls_linger
    if errorlevel 1 exit /b 1
)
rem External plugins ship as one zip per plugin inside plugins\: the host expands
rem <name>.zip into the neighboring <name>\ on load. A public build has no
rem plugins\ checkout, so the released package carries built-in plugins only.
if exist plugins (
    python packaging\build_plugins.py --source plugins --output dist\lvjiang\plugins
    if errorlevel 1 exit /b 1
)
xcopy /e /i /y data\adb dist\lvjiang\data\adb >nul
if errorlevel 1 exit /b 1

rem Publish game, architecture/DSL, user guide and Agent documentation when mcp_server plugin is present.
if exist plugins\lvjiang-plugins\mcp_server\build_bundle.py (
    uv run python plugins\lvjiang-plugins\mcp_server\build_bundle.py --output dist\lvjiang\docs --zip dist\lvjiang-agent-v%APP_VERSION%.zip
    if errorlevel 1 exit /b 1
) else if exist plugins\mcp_server\build_bundle.py (
    uv run python plugins\mcp_server\build_bundle.py --output dist\lvjiang\docs --zip dist\lvjiang-agent-v%APP_VERSION%.zip
    if errorlevel 1 exit /b 1
)

rem License text ships with the binary: the disclaimer and liability limit only
rem protect if they travel with the software, not just the download page.
rem Named .txt so it opens on double-click; the installer picks it up via
rem [Files] Source: ..\dist\lvjiang\* and needs no change.
copy /y LICENSE dist\lvjiang\LICENSE.txt >nul
if errorlevel 1 exit /b 1

powershell -NoProfile -Command "Compress-Archive -Path dist/lvjiang -DestinationPath dist/lvjiang-v%APP_VERSION%-win64.zip -Force"
if errorlevel 1 exit /b 1

echo.
echo [package] Output: dist\lvjiang\lvjiang.exe
echo [package] Output: dist\lvjiang\lvjiang-cli.exe
echo [package] Output: dist\lvjiang-v%APP_VERSION%-win64.zip

rem --- Inno Setup installer ---
rem Try PATH first, then default install locations
where iscc >nul 2>&1
if %errorlevel%==0 (
    set ISCC=iscc
) else if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" (
    set ISCC="C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
) else if exist "C:\Program Files\Inno Setup 6\ISCC.exe" (
    set ISCC="C:\Program Files\Inno Setup 6\ISCC.exe"
) else if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" (
    set ISCC="%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
) else (
    echo [package] Inno Setup not found, skipping installer build
    echo [package] Install from: https://jrsoftware.org/isdl.php
    exit /b 0
)

%ISCC% /DAppVersion=%APP_VERSION% packaging\installer.iss
if errorlevel 1 (
    echo [package] Inno Setup build failed
    exit /b 1
)

echo [package] Output: dist\lvjiang-v%APP_VERSION%-win64-setup.exe
