@echo off
echo Installing Nefarius HidHide via winget (UAC prompt will appear)...
winget install -e --id Nefarius.HidHide --accept-source-agreements --accept-package-agreements
echo.
echo IMPORTANT: Please REBOOT Windows once after installing HidHide so the filter driver loads.
pause
