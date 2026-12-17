#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID == 0 ]] || { echo 'Run with sudo'; exit 1; }
command -v liquidctl
command -v python3
liquidctl --match HX1000i list
install -d -m 755 /usr/local/lib/terra-hx1000i
cat > /usr/local/lib/terra-hx1000i/fan.py <<'PY'
import time, subprocess, json, math
def setfan(n):
 subprocess.run(['/usr/bin/liquidctl','--match','HX1000i','set','fan','speed',str(n)],check=True,timeout=10)
def read():
 d=json.loads(subprocess.check_output(['/usr/bin/sensors','-j','corsairpsu-*'],timeout=5))
 if len(d)!=1: raise ValueError('Expected exactly one PSU')
 p=next(iter(d.values()))
 t=float(p['vrm temp']['temp1_input']); c=float(p['case temp']['temp2_input']); r=float(p['psu fan']['fan1_input'])
 if not all(map(math.isfinite,(t,c,r))) or not 0<t<110 or not 0<c<110 or r<0: raise ValueError('Invalid telemetry')
 return t,c,r
speed=100
setfan(speed)
last=time.monotonic(); report=0; zero=0
while True:
 try:
  t,c,r=read()
  target=100 if t>=65 or c>=55 else 80 if t>=60 or c>=50 else 65 if t>=55 or c>=45 else 50 if t>=50 else 40
  zero=zero+1 if r<100 else 0
  if zero>=3: target=100
  now=time.monotonic()
  if target>speed or (target<speed and now-last>=60):
   setfan(target); speed=target; last=now
  elif now-last>=60:
   setfan(speed); last=now
  if now-report>=30 or zero>=3:
   print(f'VRM={t:.1f}C case={c:.1f}C fan={r:.0f}RPM requested={speed}%'+(' WARNING: fan not spinning' if zero>=3 else ''),flush=True); report=now
 except Exception as e:
  print(f'Cooling fail-safe: {e}',flush=True)
  setfan(100); speed=100; last=time.monotonic()
 time.sleep(5)
PY
python3 -m py_compile /usr/local/lib/terra-hx1000i/fan.py
cat > /etc/systemd/system/terra-hx1000i-fan.service <<'UNIT'
[Unit]
Description=Terra HX1000i conservative fan controller
[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/lib/terra-hx1000i/fan.py
ExecStopPost=/usr/bin/liquidctl --match HX1000i set fan speed 100
Restart=always
RestartSec=5
NoNewPrivileges=yes
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now terra-hx1000i-fan.service
systemctl status terra-hx1000i-fan.service --no-pager
