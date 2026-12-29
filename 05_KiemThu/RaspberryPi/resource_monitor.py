"""Low-rate Linux resource sampling, using only the Python standard library.

CPU process percentages use 100% per fully occupied core (up to 400% on Pi4).
System percentages use 100% for the whole machine. Chromium RSS is a sum of
process RSS and double-counts shared pages; it is not physical memory usage.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import threading
import time


def _number_file(path, scale=1.0):
    try:
        return float(Path(path).read_text().strip()) / scale
    except (OSError, ValueError):
        return None


def _cpus():
    rows = {}
    for line in Path('/proc/stat').read_text().splitlines():
        fields = line.split()
        if not fields or not fields[0].startswith('cpu'):
            continue
        # guest and guest_nice are already included in user and nice.
        values = [int(v) for v in fields[1:9]]
        values += [0] * (8-len(values))
        rows[fields[0]] = values
    return rows


def _cpu_delta(old, new):
    result = {}
    for name, values in new.items():
        previous = old.get(name)
        if previous is None:
            result[name] = None
            continue
        delta = [a-b for a,b in zip(values,previous)]
        total = sum(delta)
        if total <= 0 or any(value < 0 for value in delta):
            result[name] = None
        else:
            result[name] = {'busy_percent':100*(total-delta[3]-delta[4])/total,
                            'iowait_percent':100*delta[4]/total}
    return result


def _memory():
    values = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        name, value = line.split(':',1)
        values[name] = int(value.strip().split()[0]) * 1024
    return {'memory_total_bytes':values['MemTotal'],
            'memory_available_bytes':values.get('MemAvailable'),
            'memory_used_total_minus_available_bytes':values['MemTotal']-values.get('MemAvailable',0),
            'swap_total_bytes':values['SwapTotal'],
            'swap_used_bytes':values['SwapTotal']-values['SwapFree']}


def _pid_values(pid):
    # comm may contain spaces or parentheses; use the final ')' boundary.
    fields = Path('/proc',str(pid),'stat').read_text().rsplit(')',1)[1].split()
    return {'ticks':int(fields[11])+int(fields[12]), 'start_ticks':int(fields[19]),
            'rss_bytes':int(fields[21])*os.sysconf('SC_PAGE_SIZE'),
            'threads':int(fields[17])}


def _discover():
    web = set()
    chromium = set()
    try:
        value = subprocess.check_output(
            ['systemctl','--user','show','pbl6-web.service','-p','MainPID','--value'],
            text=True,timeout=2,stderr=subprocess.DEVNULL).strip()
        if value.isdecimal() and int(value)>0:
            web.add(int(value))
    except (OSError, subprocess.SubprocessError):
        pass
    for item in Path('/proc').iterdir():
        if not item.name.isdecimal():
            continue
        try:
            command = (item/'cmdline').read_bytes().replace(b'\0',b' ')
            pid = int(item.name)
            if b'attendance_app.cli' in command and b' serve ' in command:
                web.add(pid)
            if (b'chromium' in command and
                    (b'kiosk-browser' in command or b'--type=' in command)):
                chromium.add(pid)
        except (OSError, ValueError):
            pass
    return web,chromium


def _distribution(values):
    good = sorted(v for v in values if isinstance(v,(int,float)) and math.isfinite(v))
    if not good:
        return {'count':0}
    return {'count':len(good),'mean':statistics.mean(good),'p50':statistics.median(good),
            'p95':good[max(0,math.ceil(.95*len(good))-1)],'max':good[-1], 'min':good[0]}


class ResourceMonitor:
    def __init__(self, outdir, *, interval=1.0):
        self.outdir=Path(outdir)
        self.interval=float(interval)
        if self.interval<=0:
            raise ValueError('Positive sampling interval required')
        self.phase='initializing'
        self.rows=[]
        self.errors=[]
        self._stop=threading.Event()
        self._thread=None
        self._started=None
        self._ticks=os.sysconf('SC_CLK_TCK')

    def start(self):
        if self._thread is not None:
            raise RuntimeError('Monitor already started')
        self.outdir.mkdir(parents=True,exist_ok=True,mode=0o700)
        self._started=time.monotonic()
        self._thread=threading.Thread(target=self._run,name='benchmark-resource-monitor',daemon=True)
        self._thread.start()
        return self

    def _run(self):
        previous_cpus=_cpus()
        previous_time=time.monotonic()
        previous_process={}
        previous_phase=self.phase
        groups={'web':set(),'chromium':set()}
        next_discover=0.0
        throttled=None
        throttle_at=None
        target=previous_time+self.interval
        with (self.outdir/'resource_samples.jsonl').open('w',encoding='utf-8') as output:
            while not self._stop.wait(max(0,target-time.monotonic())):
                now=time.monotonic()
                phase=self.phase
                try:
                    if now>=next_discover:
                        web, chromium=_discover()
                        groups={'web':web,'chromium':chromium}
                        try:
                            text=subprocess.check_output(['vcgencmd','get_throttled'],
                                text=True,timeout=2,stderr=subprocess.DEVNULL).strip()
                            throttled=int(text.split('=',1)[1],16)
                            throttle_at=now
                        except (OSError,ValueError,IndexError,subprocess.SubprocessError):
                            throttled=None
                        next_discover=now+5
                    current_cpus=_cpus()
                    elapsed=now-previous_time
                    current_process={}
                    row={'monotonic_seconds':now,'elapsed_seconds':now-self._started,
                         'wall_utc':dt.datetime.now(dt.timezone.utc).isoformat(),
                         'phase':phase,'interval_seconds':elapsed,
                         'phase_transition_interval':phase!=previous_phase,
                         'cpu':_cpu_delta(previous_cpus,current_cpus),
                         'temperature_c':_number_file('/sys/class/thermal/thermal_zone0/temp',1000),
                         'cpu0_frequency_mhz':_number_file('/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq',1000),
                         'throttled_mask':throttled,
                         'throttled_observation_age_seconds':None if throttle_at is None else now-throttle_at,
                         'load_average':list(os.getloadavg()),**_memory()}
                    for group,pids in groups.items():
                        ticks=0
                        rss=0
                        threads=0
                        present=0
                        comparable=0
                        for pid in pids:
                            try:
                                item=_pid_values(pid)
                            except (OSError,ValueError,IndexError):
                                continue
                            current_process[pid]=item
                            present+=1
                            rss+=item['rss_bytes']
                            threads+=item['threads']
                            old=previous_process.get(pid)
                            if old and old['start_ticks']==item['start_ticks'] and item['ticks']>=old['ticks']:
                                ticks+=item['ticks']-old['ticks']
                                comparable+=1
                        row[group+'_cpu_percent_one_core_100']=100*ticks/self._ticks/elapsed if comparable else None
                        row[group+'_rss_sum_bytes']=rss
                        row[group+'_process_count']=present
                        row[group+'_comparable_process_count']=comparable
                        row[group+'_thread_count']=threads
                    row['cpu_system_busy_percent']=row['cpu'].get('cpu',{}).get('busy_percent') if row['cpu'].get('cpu') else None
                    row['cpu_system_iowait_percent']=row['cpu'].get('cpu',{}).get('iowait_percent') if row['cpu'].get('cpu') else None
                    self.rows.append(row)
                    output.write(json.dumps(row,allow_nan=False)+'\n')
                    output.flush()
                    previous_cpus=current_cpus
                    previous_process=current_process
                    previous_time=now
                    previous_phase=phase
                except Exception as exc:
                    self.errors.append({'elapsed_seconds':now-self._started,'type':type(exc).__name__})
                target+=self.interval
                if target<time.monotonic():
                    target=time.monotonic()+self.interval

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(8)
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError('Resource sampler did not stop')
        keys=['cpu_system_busy_percent','cpu_system_iowait_percent','temperature_c',
              'cpu0_frequency_mhz','web_cpu_percent_one_core_100','web_rss_sum_bytes',
              'chromium_cpu_percent_one_core_100','chromium_rss_sum_bytes',
              'memory_used_total_minus_available_bytes','memory_available_bytes','swap_used_bytes']
        phases={}
        for phase in dict.fromkeys(row['phase'] for row in self.rows):
            rows=[row for row in self.rows if row['phase']==phase and not row['phase_transition_interval']]
            phases[phase]={'samples':len(rows),'statistics':{k:_distribution(r.get(k) for r in rows) for k in keys},
                'throttled_masks':sorted({r['throttled_mask'] for r in rows if r['throttled_mask'] is not None})}
        summary={'sample_interval_seconds':self.interval,'samples':len(self.rows),'phases':phases,'errors':self.errors,
                 'notes':['System CPU uses 100 percent for all cores; process CPU uses 100 percent per core.',
                          'Chromium RSS sum double counts shared pages; use system MemAvailable for physical capacity.',
                          'PID discovery and throttled flags update every 5 seconds; short-lived workers may be missed.',
                          'Phase-boundary intervals are excluded from phase statistics.',
                          'RSS is resident memory, not proportional set size; no smaps polling is used.']}
        (self.outdir/'resource_summary.json').write_text(json.dumps(summary,indent=2),encoding='utf-8')
        return summary
