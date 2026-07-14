<#
.SYNOPSIS
    Compile a Mad Pascal program for the Commander X16 with the
    x16_library (MADS edition) bound in, and emit the listing + label
    table the debugger's source map needs.

.DESCRIPTION
    Pipeline (adapted from the x16_MadPascal project's build.ps1, plus
    the -l/-t outputs pasmap.py consumes):

        prog.pas --mp--> prog.a65 --(inject x16lib)--> --mads--> PROG.PRG
                                                                 + .lst + .lab

    Mad Pascal emits a MADS .a65; x16_library's src is also MADS, so the
    library is spliced straight into that .a65 and handed to one MADS run.
    Two integration snags are handled (see the x16_MadPascal README):

    1. Zero page. Mad Pascal's RTL + expression stack fill $22..$75, so
       there is no room for the library's scratch block. We shrink the
       expression stack (STACKWIDTH 16 -> -StackWidth) and pin the library
       at X16_ZP=$70 (in binding/x16lib_link.asm).
    2. Symbol clashes. binding/compat/ holds guarded copies of the
       library's const files so Mad Pascal's r0..r15 / KERNAL / VERA
       definitions win and the "declared twice" errors disappear.

    The .a65, .prg, .lst and .lab all land in $OutDir (default build\), so
    tools\pasmap.py finds them next to each other.

.EXAMPLE
    .\build.ps1 -Source examples\bounce.pas
#>
[CmdletBinding()]
param(
    [string]$Source = 'examples\bounce.pas',   # .pas file to build
    [string[]]$Modules = @('ALL'),             # X16_USE_* modules, or ALL
    [int]$StackWidth = 12,                     # MP expression-stack depth (<=14 frees ZP top)
    [string]$OutDir = 'build'
)

$ErrorActionPreference = 'Stop'
function Fail([string]$m) { Write-Host $m -ForegroundColor Red; exit 1 }

$root  = $PSScriptRoot
$mp    = Join-Path $root 'madpascal-sdk\bin\mp.exe'
$mplib = Join-Path $root 'madpascal-sdk\lib'
$mpbas = Join-Path $root 'madpascal-sdk\base'
$mads  = Join-Path $root 'mads-sdk\mads.exe'
$bind  = Join-Path $root 'binding'
$cmpt  = Join-Path $root 'binding\compat'
$lib   = Join-Path $root 'binding\x16lib'
$units = Join-Path $root 'units'

foreach ($t in @($mp, $mads)) { if (-not (Test-Path $t)) { Fail "missing tool: $t" } }
if (-not (Test-Path $Source)) { Fail "source not found: $Source" }
if (-not (Test-Path $OutDir)) { New-Item -ItemType Directory -Path $OutDir | Out-Null }

$name = [IO.Path]::GetFileNameWithoutExtension($Source)
# Mad Pascal writes <source>.a65 next to the .pas; we edit it in place,
# then let MADS write the .prg/.lst/.lab into $OutDir.
$srcA65 = [IO.Path]::ChangeExtension($Source, '.a65')
$a65 = Join-Path $OutDir "$name.a65"
$prg = Join-Path $OutDir "$name.prg"
$lst = Join-Path $OutDir "$name.lst"
$lab = Join-Path $OutDir "$name.lab"

# --- 1. Mad Pascal: .pas -> .a65 -------------------------------------
Write-Host "mp    $Source" -ForegroundColor Cyan
& $mp "-target:x16" "-ipath:$mplib" "-ipath:$units" $Source | Out-Null
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $srcA65)) { Fail 'Mad Pascal compilation failed' }

# --- 2. free the top of zero page ------------------------------------
$text = [IO.File]::ReadAllText($srcA65)
$text = $text -replace "STACKWIDTH`t= 16", "STACKWIDTH`t= $StackWidth"

# --- 3. splice the library in just before DATAORIGIN -----------------
$moduleDefs = ($Modules | ForEach-Object {
    if ($_ -match '^(?i)ALL$') { 'X16_USE_ALL = 1' }
    else { "X16_USE_$($_.ToUpper()) = 1" }
}) -join "`n"

$inject = @"

; ==== x16lib binding (injected by build.ps1) ====
$moduleDefs
    icl "x16lib_link.asm"
"@

$anchor = [regex]"(?m)^.*\.print 'CODE: '.*$"
if (-not $anchor.IsMatch($text)) { Fail 'could not find CODE: anchor in .a65 (Mad Pascal layout changed?)' }
$text = $anchor.Replace($text, { param($m) $m.Value + $inject }, 1)
# write the edited .a65 into build\ so the whole build is self-contained
[IO.File]::WriteAllText($a65, $text)

# --- 4. MADS: .a65 -> .prg + listing (-l) + label table (-t) ---------
# -l/-t feed tools\pasmap.py: the listing gives .a65-line -> address and
# echoes the "; optimize ... line = N" markers; the .lab gives variable
# addresses. -i:$cmpt first so compat/ overrides win over the vendored lib.
Write-Host "mads  $a65 -> $prg (+ .lst, .lab)" -ForegroundColor Cyan
& $mads $a65 -x "-i:$cmpt" "-i:$mpbas" "-i:$bind" "-i:$lib" `
    "-o:$prg" "-l:$lst" "-t:$lab" | ForEach-Object {
    if ($_ -match '(?i)error') { Write-Host $_ -ForegroundColor Red } else { Write-Host $_ }
}
if ($LASTEXITCODE -ne 0) { Fail 'MADS assembly failed' }
Write-Host "      $((Get-Item $prg).Length) bytes -> $prg" -ForegroundColor Green
