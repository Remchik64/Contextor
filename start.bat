@echo off
REM ============================================================
REM  Contextor — запуск на Windows
REM
REM  Двойной клик      -> чат
REM  start.bat --web   -> веб-интерфейс на http://localhost:5006
REM  start.bat --check -> только проверить окружение
REM ============================================================

REM Кириллица в консоли Windows
chcp 65001 >nul 2>&1
setlocal

cd /d "%~dp0"

REM Ищем Python: сначала venv проекта, потом системный.
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY if exist ".venv\bin\python.exe" set "PY=.venv\bin\python.exe"
if not defined PY (
    where py >nul 2>&1 && set "PY=py"
)
if not defined PY (
    where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo Python не найден.
    echo Установи Python 3.10+ с python.org и отметь "Add to PATH".
    pause
    exit /b 1
)

REM Токенизаторы нужны для точного бюджета.
if not exist "kernel\tokenizers\qwen2.5-tokenizer.json" (
    echo Токенизаторы не найдены. Бюджет будет приблизительным.
    echo Загрузить сейчас? [y/N]
    set /p ANSWER=
    if /i "%ANSWER%"=="y" (
        bash scripts/fetch-tokenizers.sh 2>nul || echo Не удалось: нужен bash или Git Bash.
    )
    echo.
)

%PY% -m kernel.launch %*

REM Если запустили двойным кликом — не закрывать окно сразу.
if "%~1"=="" pause
