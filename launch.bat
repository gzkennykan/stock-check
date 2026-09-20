@echo off
REM Wait for the network after boot (10 second delay).
REM NOTE: keep this file ASCII-only. cmd decodes a .bat using the console
REM codepage (GBK on this machine), so UTF-8 non-ASCII bytes get mis-decoded
REM and can swallow a line break, making the line tail run as a bogus command.
timeout /t 10 /nobreak >nul
cd /d "%~dp0"
set STREAMLIT_SERVER_HEADLESS=true
start "" http://localhost:8501
streamlit run app.py --server.port 8501
