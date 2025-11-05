Param(
  [string]$Name = "CourseBot",
  [string]$Entry = "app/entry.py"
)

$ErrorActionPreference = "Stop"

Write-Host "[+] Using Python: $(python --version)"
python -m pip install -U pip setuptools wheel pyinstaller

Write-Host "[+] Building $Name.exe ..."
pyinstaller --noconfirm --clean `
  --name $Name `
  --onefile `
  --add-data "templates;templates" `
  --add-data "static;static" `
  $Entry

Write-Host "[+] Done. Artifact: dist/$Name.exe"
Write-Host "    Double-click to run, it will open the browser automatically."

