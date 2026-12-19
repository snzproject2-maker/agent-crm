# Interactive Windows-side adapter for the dedicated VirtualBox shared directory.
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$utf8 = New-Object System.Text.UTF8Encoding($false)
$lock = $null
try {
    $lock = [IO.File]::Open((Join-Path $root 'worker.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    while ($true) {
        foreach ($dir in (Get-ChildItem -LiteralPath $root -Directory)) {
            if ($dir.Name -notmatch '^job-[0-9a-f]{32}$') { continue }
            $request = Join-Path $dir.FullName 'request.json'
            $response = Join-Path $dir.FullName 'response.json'
            if (!(Test-Path -LiteralPath $request) -or (Test-Path -LiteralPath $response)) { continue }
            try {
                $job = [IO.File]::ReadAllText($request) | ConvertFrom-Json
                if ($job.operation -eq 'status') {
                    $classes = @(Get-ChildItem Registry::HKEY_CLASSES_ROOT |
                        Where-Object { $_.PSChildName -match '^(LiraFem\.|Sapfir\.|ObjectDBX\.AxDbDocument\.|AutoCAD\.Application\.)' } |
                        ForEach-Object { $_.PSChildName })
                    $value = @{registered_classes=$classes; lira_fem_com=($null -ne [type]::GetTypeFromProgID('LiraFem.Application'))}
                } elseif ($job.operation -eq 'dwg') {
                    $offset=[int]$job.offset; $count=[int]$job.count
                    if ($offset -lt 0 -or $count -lt 1 -or $count -gt 50) { throw 'Invalid page' }
                    $db=$null
                    try {
                        $version = @(Get-ChildItem Registry::HKEY_CLASSES_ROOT |
                          Where-Object { $_.PSChildName -match '^ObjectDBX\.AxDbDocument\.\d+$' } |
                          Sort-Object { [int]($_.PSChildName.Split('.')[-1]) } -Descending |
                          Select-Object -First 1)
                        if ($version) {
                            $db=New-Object -ComObject ($version[0].PSChildName)
                        } else {
                            # Some installations expose ObjectDBX only through AutoCAD's factory.
                            $acad=[Runtime.InteropServices.Marshal]::GetActiveObject('AutoCAD.Application')
                            $major=([string]$acad.Version).Split('.')[0]
                            $db=$acad.GetInterfaceObject("ObjectDBX.AxDbDocument.$major")
                        }
                        $db.Open((Join-Path $dir.FullName 'input.dwg'))
                        $model=$db.ModelSpace; $rows=@()
                        for ($i=$offset; $i -lt [Math]::Min($model.Count,($offset+$count)); $i++) {
                            $e=$model.Item($i); $record=@{handle=$e.Handle;layer=$e.Layer;type=$e.ObjectName}
                            if ($e.ObjectName -eq 'AcDbLine') {$record.start=$e.StartPoint;$record.end=$e.EndPoint}
                            $rows+=$record
                        }
                        $value=@{total=$model.Count;rows=$rows;offset=$offset;units='drawing units; verify INSUNITS'}
                    } finally { if ($db) {[void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($db)} }
                } else { throw 'Unsupported operation' }
                $result=@{ok=$true;result=$value}
            } catch { $result=@{ok=$false;error=$_.Exception.Message} }
            if (Test-Path -LiteralPath $dir.FullName) {
                $tmp=Join-Path $dir.FullName 'response.pending'
                [IO.File]::WriteAllText($tmp, ($result | ConvertTo-Json -Depth 8 -Compress), $utf8)
                [IO.File]::Move($tmp,$response)
            }
        }
        Start-Sleep -Milliseconds 500
    }
} finally {if ($lock) {$lock.Dispose()}}
