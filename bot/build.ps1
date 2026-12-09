# Builds the Cruz Scribe bridge with the Visual Studio C++ compiler (cl.exe) and the Zoom Meeting SDK.
# Run from the project folder: .\bot\build.ps1
# Copies the SDK runtime files next to the built program so it can run.

$vcvars = "C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat"
if (-not (Test-Path $vcvars)) {
    throw "Could not find vcvars64.bat. Check the Visual Studio install path."
}

$botDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe = Join-Path $botDir "cruzscribe_bot.exe"
$objDir = Join-Path $botDir "obj"
New-Item -ItemType Directory -Path $objDir -Force | Out-Null

# vswhere.exe lives in the Visual Studio Installer folder; the setup script needs it on PATH.
$env:PATH = "$env:PATH;${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer"

# Windows SDK headers and libraries. The setup script does not add these, so they are passed explicitly.
$winSdk = "${env:ProgramFiles(x86)}\Windows Kits\10"
$winSdkVersion = "10.0.26100.0"
$winIncludes = "/I`"$winSdk\Include\$winSdkVersion\um`" /I`"$winSdk\Include\$winSdkVersion\shared`" /I`"$winSdk\Include\$winSdkVersion\ucrt`""
$winLibs = "/LIBPATH:`"$winSdk\Lib\$winSdkVersion\um\x64`" /LIBPATH:`"$winSdk\Lib\$winSdkVersion\ucrt\x64`""

# Zoom Meeting SDK headers and import library (from the downloaded package).
$zoomRoot = Join-Path $botDir "..\sdk\windows\zoom-sdk-windows-7.2.5.52204\x64"
$zoomInclude = "/I`"$zoomRoot\h`""
$zoomLib = "/LIBPATH:`"$zoomRoot\lib`" sdk.lib"

$sources = "`"$botDir\src\main.cpp`" `"$botDir\src\zoom_session.cpp`""
# PowerShell garbles nested quotes when passing this to cmd, so the command goes in a .cmd file instead.
$compileFile = Join-Path $botDir "build_cl.cmd"
# Library folders go in LIB, which the linker reads; this avoids spaces in quoted linker options.
$libDirs = "$winSdk\Lib\$winSdkVersion\um\x64;$winSdk\Lib\$winSdkVersion\ucrt\x64;$zoomRoot\lib"
# Each step goes on its own line so the environment set by vcvars is ready before LIB is extended.
$compileLines = @(
    "call `"$vcvars`"",
    "set `"LIB=%LIB%;$libDirs`"",
    "cl /nologo /EHsc /std:c++17 /W3 /DWIN32 /D_WINDOWS /DNDEBUG $zoomInclude $winIncludes /Fo$objDir\ /Fe`"$exe`" $sources ws2_32.lib user32.lib sdk.lib"
)
Set-Content -Path $compileFile -Value $compileLines -Encoding ascii

& "$env:SystemRoot\System32\cmd.exe" /c "`"$compileFile`""
if ($LASTEXITCODE -ne 0) { throw "Build failed (exit code $LASTEXITCODE)" }

# Copy the SDK runtime (DLLs and language files) next to the program.
Copy-Item -Path "$zoomRoot\bin\*.dll" -Destination $botDir -Force
Copy-Item -Path "$zoomRoot\bin\language" -Destination $botDir -Recurse -Force

"Built: $exe"
