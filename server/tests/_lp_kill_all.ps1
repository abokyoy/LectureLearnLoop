# 重启闭环第一步：枚举所有运行 app.py 的 python 进程并全部杀掉（防 P051 Windows 双绑定端口劫持），再验端口
$procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'app\.py' }
foreach ($p in $procs) {
    Write-Output ("KILL PID=" + $p.ProcessId + " START=" + $p.CreationDate + " CMD=" + $p.CommandLine)
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 2
$up = Test-NetConnection -ComputerName 127.0.0.1 -Port 6001 -InformationLevel Quiet -WarningAction SilentlyContinue
if ($up) { Write-Output 'PORT_STILL_UP' ; exit 1 } else { Write-Output 'PORT_FREE' }
