param (
    [Parameter(Mandatory=$true)][string]$MeetingId,
    [Parameter(Mandatory=$true)][string]$Passcode
)

$projectDir = "C:\Users\vaibhav\Desktop\CruzScribe"
Set-Location "$projectDir\web_bot"

Write-Host "===============================================" -ForegroundColor Cyan
Write-Host " Launching Cruz Scribe Standalone Web Bot      " -ForegroundColor Cyan
Write-Host " Can join ANY Zoom meeting without SDK limits! " -ForegroundColor Green
Write-Host "===============================================" -ForegroundColor Cyan

& "..\.venv\Scripts\python.exe" zoom_standalone_bot.py --meeting $MeetingId --passcode $Passcode
