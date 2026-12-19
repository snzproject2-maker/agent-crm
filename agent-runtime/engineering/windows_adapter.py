"""Fixed read operations over the project's Windows OpenSSH connection."""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def powershell(body):
    script = "$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);" + body
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        result = subprocess.run(["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                                 "-oConnectTimeout=4", "-p", "2222", "agent@127.0.0.1",
                                 "powershell.exe", "-NoProfile", "-NonInteractive",
                                 "-EncodedCommand", encoded], timeout=30, capture_output=True)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Windows не ответила за 30 секунд") from exc
    if result.returncode:
        err = result.stderr.decode(errors="replace")
        if "Host key verification failed" in err:
            raise RuntimeError("Требуется проверенный ключ хоста Windows SSH")
        if "Permission denied" in err:
            raise RuntimeError("Windows SSH требует настроенный ключ пользователя agent")
        raise RuntimeError("Операция Windows не выполнена. Проверьте SSH, Guest Additions и регистрацию COM.")
    return json.loads(result.stdout.decode("utf-8-sig"))


def probe():
    return powershell("""
    $out=@();foreach($id in 'LiraFem.Application','AutoCAD.Application','ObjectDBX.AxDbDocument.25'){
        $out+=@{progid=$id;registered=($null -ne [type]::GetTypeFromProgID($id))}
    };ConvertTo-Json -InputObject $out -Compress
    """)


def read_dwg(path, offset, count):
    share = Path(os.environ.get("ENGINEERING_EXCHANGE", Path.home()/"Обмен"))
    with tempfile.TemporaryDirectory(prefix="crm-dwg-", dir=share) as folder:
        shutil.copyfile(path, Path(folder)/"input.dwg")
        # Only generated basename and validated integers enter the fixed command.
        unc = r"\\VBOXSVR\exchange" + "\\" + Path(folder).name + r"\input.dwg"
        body = """
        $db=New-Object -ComObject ObjectDBX.AxDbDocument.25
        try {
          $db.Open('FILEPATH')
          $model=$db.ModelSpace;$rows=@()
          for($i=OFFSET;$i -lt [Math]::Min($model.Count,(OFFSET+LIMIT));$i++){
            $e=$model.Item($i)
            $r=@{handle=$e.Handle;layer=$e.Layer;type=$e.ObjectName}
            if($e.ObjectName -eq 'AcDbLine'){$r.start=$e.StartPoint;$r.end=$e.EndPoint}
            $rows+=$r
          }
          @{total=$model.Count;rows=$rows;offset=OFFSET;units='drawing units; check INSUNITS'} | ConvertTo-Json -Depth 6 -Compress
        } finally {[void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($db)}
        """
        return powershell(body.replace("FILEPATH", unc).replace("OFFSET", str(offset)).replace("LIMIT", str(count)))
