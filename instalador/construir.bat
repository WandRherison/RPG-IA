@echo off
rem Gera dist\RPG-IA.exe (lancador) e, se o Inno Setup estiver instalado, instalador\Output\RPG-IA-Setup.exe
cd /d "%~dp0.."
python instalador\pyinstaller_run.py --noconfirm --onefile --windowed --name RPG-IA --icon instalador\rpg.ico ^
  --add-data "index.html;." --add-data "server.py;." --add-data "instalador\rpg.ico;." --hidden-import server --exclude-module faster_whisper --exclude-module ctranslate2 --exclude-module av --exclude-module huggingface_hub --exclude-module tokenizers --exclude-module onnxruntime --exclude-module numpy --exclude-module torch --exclude-module PIL --exclude-module matplotlib --exclude-module pandas --exclude-module scipy launcher.py || goto :erro
set ISCC="%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist %ISCC% set ISCC="%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if exist %ISCC% (%ISCC% instalador\rpg-ia.iss || goto :erro) else echo Inno Setup nao encontrado: so o dist\RPG-IA.exe foi gerado.
echo Pronto.
goto :eof
:erro
echo Falhou.
exit /b 1
