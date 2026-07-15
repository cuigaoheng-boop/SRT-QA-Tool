@echo off
chcp 65001 >nul
setlocal EnableExtensions EnableDelayedExpansion

REM ====================================================================
REM  SRT 字幕质检工具 · Windows 一键打包
REM
REM  在「Windows 电脑」上双击本文件（或在 cmd 里运行）。
REM  产物：dist\SRT-QA-Tool-1.0-Windows.zip
REM        解压后运行里面的 SRT-QA-Tool.exe
REM
REM  前置：已安装 Python 3.11 / 3.12（勾选 Add to PATH）
REM ====================================================================

cd /d "%~dp0"

set "APP_NAME=SRT-QA-Tool"
set "VERSION=1.0"
set "ZIP_NAME=%APP_NAME%-%VERSION%-Windows.zip"
set "VENV_DIR=%~dp0venv"

echo.
echo =========================================================
echo   SRT 字幕质检工具 · Windows 打包
echo =========================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 找不到 python。请先安装 Python 3.11 或 3.12：
    echo        https://www.python.org/downloads/windows/
    echo        安装时勾选 "Add python.exe to PATH"
    pause
    exit /b 1
)

echo [1/6] Python：
python --version

if not exist "%VENV_DIR%\Scripts\python.exe" (
    echo [2/6] 创建虚拟环境 venv ...
    python -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo [错误] venv 创建失败
        pause
        exit /b 1
    )
) else (
    echo [2/6] 已有虚拟环境，跳过创建
)

echo [3/6] 安装 / 更新依赖（首次约 5-15 分钟，需联网）...
call "%VENV_DIR%\Scripts\activate.bat"
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo [错误] 依赖安装失败。请检查网络，或换成国内镜像后再试：
    echo   python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
    pause
    exit /b 1
)

if not exist "assets\app_icon.ico" (
    echo [提示] 缺少 assets\app_icon.ico，尝试用 PNG 生成...
    python -c "from PIL import Image; from pathlib import Path; p=Path('assets/app_icon_1024.png'); Image.open(p).convert('RGBA').save('assets/app_icon.ico', format='ICO', sizes=[(16,16),(32,32),(48,48),(64,64),(128,128),(256,256)]); print('OK')"
    if errorlevel 1 (
        echo [错误] 生成 .ico 失败，请确认 assets\app_icon_1024.png 存在
        pause
        exit /b 1
    )
)

echo [4/6] 清理旧产物...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [5/6] PyInstaller 打包（约 2-5 分钟）...
pyinstaller srt-qa-tool.spec --clean --noconfirm
if errorlevel 1 (
    echo [错误] PyInstaller 打包失败
    pause
    exit /b 1
)

if not exist "dist\%APP_NAME%\%APP_NAME%.exe" (
    echo [错误] 找不到 dist\%APP_NAME%\%APP_NAME%.exe
    pause
    exit /b 1
)

REM 把 Windows 安装说明塞进发布包
copy /Y "scripts\INSTALL_WINDOWS.txt" "dist\%APP_NAME%\使用说明.txt" >nul 2>&1

echo [6/6] 压缩成 zip...
if exist "dist\%ZIP_NAME%" del /f /q "dist\%ZIP_NAME%"

powershell -NoProfile -Command ^
  "Compress-Archive -Path 'dist\%APP_NAME%\*' -DestinationPath 'dist\%ZIP_NAME%' -Force"
if errorlevel 1 (
    echo [警告] PowerShell 压缩失败，请手动把 dist\%APP_NAME%\ 打成 zip
) else (
    echo.
    echo =========================================================
    echo   完成！
    echo   安装包：dist\%ZIP_NAME%
    echo.
    echo   发给同事：发这个 zip 即可。
    echo   同事解压后双击 SRT-QA-Tool.exe
    echo   首次运行会下载 Whisper 模型（约 500 MB，需联网）
    echo =========================================================
)

echo.
pause
endlocal
