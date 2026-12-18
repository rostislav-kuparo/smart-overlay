@echo off
chcp 65001 >nul
if not exist "%~dp0boot\python.exe" (
    echo Спочатку розпакуйте архів: права кнопка - «Видобути все», потім запустіть цей файл з папки.
    echo Сначала распакуйте архив: правая кнопка - «Извлечь всё», потом запустите этот файл из папки.
    echo Extract the archive first: right click - Extract All, then run this file from the folder.
    pause
    exit /b 1
)
"%~dp0boot\python.exe" -X utf8 "%~dp0boot\installer.py" %*
if errorlevel 1 pause
