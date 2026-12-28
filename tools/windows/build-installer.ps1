# Build the self-contained AirUSB-Setup-x64.zip (maintainers only; needs
# PyInstaller + PyMuPDF + Pillow + pywin32 + zeroconf + psutil).
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Push-Location $here
try {
    python -m PyInstaller --noconfirm --clean --onedir --windowed `
        --name "AirUSB-Setup" `
        --add-data "airprint-bridge.py;." `
        --add-data "SHA256SUMS.txt;." `
        --add-binary "USBip-0.9.8.1-x64.exe;." `
        --add-binary "USBip-0.9.8.1-arm64.exe;." `
        --hidden-import "pymupdf" `
        --hidden-import "PIL" --hidden-import "PIL.Image" `
        --hidden-import "win32gui" --hidden-import "win32print" --hidden-import "win32con" `
        --hidden-import "zeroconf" --hidden-import "tkinter" `
        "airusb-setup.py"
    # Prune unused PyMuPDF AI layout models, dev headers and numpy/OpenBLAS
    $root = "dist\AirUSB-Setup\_internal"
    foreach ($p in @("$root\pymupdf\layout", "$root\pymupdf\mupdf-devel", "$root\numpy", "$root\numpy.libs")) {
        if (Test-Path $p) { Remove-Item -Recurse -Force $p }
    }
    Get-ChildItem "$root\PIL" -Filter "_avif*.pyd" -ErrorAction SilentlyContinue | Remove-Item -Force
    if (Test-Path "AirUSB-Setup-x64.zip") { Remove-Item -Force "AirUSB-Setup-x64.zip" }
    python -c "
import zipfile
from pathlib import Path
src = Path('dist/AirUSB-Setup')
with zipfile.ZipFile('AirUSB-Setup-x64.zip', 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for f in sorted(src.rglob('*')):
        if f.is_file(): z.write(f, f.relative_to(src))
print('zip size MB:', round(Path('AirUSB-Setup-x64.zip').stat().st_size/1e6, 1))
"
    "Built: $(Join-Path $here 'AirUSB-Setup-x64.zip')"
} finally { Pop-Location }
