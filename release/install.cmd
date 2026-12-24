@echo off
chcp 65001 >nul
if not exist "%~dp0boot\python.exe" (
    echo Спочатку розпакуйте архів: права кнопка - «Видобути все», потім запустіть цей файл з папки.
    echo Сначала распакуйте архив: правая кнопка - «Извлечь всё», потом запустите этот файл из папки.
    echo Extract the archive first: right click - Extract All, then run this file from the folder.
    pause
    exit /b 1
)
if /i "%PROCESSOR_ARCHITECTURE%"=="x86" if not defined PROCESSOR_ARCHITEW6432 (
    echo Потрібна 64-бітна Windows 10 або 11.
    echo Нужна 64-битная Windows 10 или 11.
    echo 64-bit Windows 10 or 11 is required.
    pause
    exit /b 1
)
"%~dp0boot\python.exe" -X utf8 "%~dp0boot\installer.py" %*
if errorlevel 1 pause
