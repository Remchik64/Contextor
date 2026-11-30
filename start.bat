@echo off
REM ============================================================
REM  Contextor — запуск одной командой (Windows)
REM
REM  Сам делает всё для первого запуска:
REM    1. находит Python
REM    2. создаёт .venv
REM    3. ставит зависимости
REM    4. скачивает токенизаторы
REM    5. проверяет движок, при нужде поднимает Ollama
REM    6. запускает веб и ждёт готовности
REM    7. открывает браузер
REM
REM  Использование:
REM    start.bat              веб-интерфейс (обычный запуск)
REM    start.bat --check      только проверка
REM    start.bat --cli        чат в терминале
REM    start.bat --no-open    без браузера
REM ============================================================

chcp 65001 >nul 2>&1
setlocal enabledelayedexpansion
title Contextor
cd /d "%~dp0"

set "PORT=5006"
if defined CONTEXTOR_PORT set "PORT=%CONTEXTOR_PORT%"
set "OPEN=1"
set "MODE=web"
set "PASSTHRU="

:parse_args
if "%~1"=="" goto args_done
if /i "%~1"=="--check"  ( set "MODE=check" & set "PASSTHRU=!PASSTHRU! --check" )
if /i "%~1"=="--cli"    ( set "MODE=cli" )
if /i "%~1"=="--no-open"( set "OPEN=0" )
if /i not "%~1"=="--check" if /i not "%~1"=="--cli" if /i not "%~1"=="--no-open" (
    set "PASSTHRU=!PASSTHRU! %~1"
)
shift
goto parse_args
:args_done

echo.
echo  ================================================
echo   Contextor - запуск
echo  ================================================

REM ── 1. Python ──────────────────────────────────────────
echo.
echo [1/7] Python
set "PY="
if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
    echo   OK: venv найден
) else (
    where py >nul 2>&1 && set "PY=py"
    if not defined PY ( where python >nul 2>&1 && set "PY=python" )
    if defined PY (
        for /f "delims=" %%v in ('%PY% --version 2^>^&1') do echo   OK: системный %%v
    ) else (
        echo   !!! Python не найден
        echo       Установи Python 3.10+ с python.org
        echo       и отметь "Add Python to PATH".
        pause
        exit /b 1
    )
)

REM ── 2. venv ────────────────────────────────────────────
echo.
echo [2/7] Виртуальное окружение
if exist ".venv\Scripts\python.exe" (
    echo   OK: уже создано
    set "PY=.venv\Scripts\python.exe"
) else (
    echo       создаю .venv ...
    %PY% -m venv .venv
    if exist ".venv\Scripts\python.exe" (
        set "PY=.venv\Scripts\python.exe"
        echo   OK: создано
    ) else (
        echo   !!! не удалось создать venv
        echo       Продолжаю с системным Python.
    )
)

REM ── 3. зависимости ─────────────────────────────────────
echo.
echo [3/7] Зависимости
%PY% -c "import tokenizers" >nul 2>&1
if errorlevel 1 (
    echo       ставлю tokenizers ...
    %PY% -m pip install -q --disable-pip-version-check tokenizers
    if errorlevel 1 (
        echo   !!! не удалось поставить tokenizers
        echo       Бюджет будет приблизительным.
    ) else (
        echo   OK: установлено
    )
) else (
    echo   OK: tokenizers уже стоит
)

REM ── 4. токенизаторы ────────────────────────────────────
echo.
echo [4/7] Токенизаторы
if not exist "kernel\tokenizers" mkdir "kernel\tokenizers"
if exist "kernel\tokenizers\qwen2.5-tokenizer.json" (
    echo   OK: уже на месте
) else (
    echo       скачиваю ~27 МБ ...
    powershell -NoProfile -Command "$ErrorActionPreference='Stop'; Invoke-WebRequest -UseBasicParsing -Uri 'https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct/resolve/main/tokenizer.json' -OutFile 'kernel/tokenizers/qwen2.5-tokenizer.json'" >nul 2>&1
    if exist "kernel\tokenizers\qwen2.5-tokenizer.json" (
        echo   OK: скачано
    ) else (
        echo   !!! не скачалось — бюджет будет приблизительным
    )
)

REM ── 5. движок ──────────────────────────────────────────
echo.
echo [5/7] Движок
curl -s --max-time 2 http://127.0.0.1:8090/health >nul 2>&1
if not errorlevel 1 (
    echo   OK: llama.cpp уже работает на 8090
    set "PASSTHRU=!PASSTHRU! --backend llamacpp --url http://127.0.0.1:8090"
    goto engine_ready
)
curl -s --max-time 2 http://127.0.0.1:11434/api/version >nul 2>&1
if not errorlevel 1 (
    echo   OK: Ollama уже работает
    goto engine_ready
)

where ollama >nul 2>&1
if errorlevel 1 (
    echo   !!! ни llama.cpp, ни Ollama
    echo       Запусти одно из двух:
    echo         ollama serve
    echo         llama-server -m model.gguf --port 8090 --host 0.0.0.0
    if "%MODE%"=="check" %PY% -m kernel.launch%PASSTHRU%
    pause
    exit /b 1
)

echo       запускаю Ollama ...
start "Ollama" /min cmd /c "ollama serve"
set /a TRY=0
:wait_ollama
set /a TRY+=1
if !TRY! GTR 15 goto ollama_timeout
timeout /t 1 /nobreak >nul
curl -s --max-time 1 http://127.0.0.1:11434/api/version >nul 2>&1
if errorlevel 1 goto wait_ollama
echo   OK: Ollama поднята
goto engine_ready
:ollama_timeout
echo   !!! Ollama не ответила за 15 с

:engine_ready

REM ── 6. запуск ──────────────────────────────────────────
echo.
echo [6/7] Запуск Contextor

if "%MODE%"=="check" (
    %PY% -m kernel.launch%PASSTHRU%
    pause
    exit /b 0
)

if "%MODE%"=="cli" (
    %PY% -m kernel.launch%PASSTHRU%
    pause
    exit /b 0
)

start "Contextor Server" /min cmd /c "%PY% -m kernel.launch --web --port %PORT%%PASSTHRU%"

set /a TRY=0
:wait_server
set /a TRY+=1
if !TRY! GTR 40 goto server_timeout
timeout /t 1 /nobreak >nul
curl -s --max-time 1 http://127.0.0.1:%PORT%/ >nul 2>&1
if errorlevel 1 goto wait_server
goto server_ready

:server_timeout
echo   !!! интерфейс не поднялся за 40 с
pause
exit /b 1

:server_ready
echo   OK: готово

REM ── 7. браузер ─────────────────────────────────────────
echo.
echo [7/7] Браузер
if "%OPEN%"=="1" (
    start "" http://127.0.0.1:%PORT%
    echo   OK: открываю http://127.0.0.1:%PORT%
) else (
    echo   OK: браузер не открываю (--no-open)
)

echo.
echo  ================================================
echo   Contextor работает

echo   Адрес: http://127.0.0.1:%PORT%
echo.
echo   Нажми любую клавишу — остановить сервер
echo  ================================================
pause >nul

echo   Останавливаю ...
for /f "tokens=5" %%p in ('netstat -aon 2^>nul ^| findstr ":%PORT% " ^| findstr "LISTENING"') do (
    taskkill /F /PID %%p >nul 2>&1
)
timeout /t 2 /nobreak >nul
exit /b 0
