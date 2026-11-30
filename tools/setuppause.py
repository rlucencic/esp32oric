#!/usr/bin/env python3
"""The setup screen opened and closed on the Tab5 while the Oric's media are
busy, its console and web API driving it (TODO's setup item, 2026-11-30).

    setuppause.py <console port> <board's IPv4> <COBRA.tap> <PAUSE.dsk> <out> [tape|disk ...]

Run with the IDF venv's Python (-I: pyserial). One process owns the console
for the whole run (<out>/console.log: boots, reset reasons, panics), and
the board's uptime is followed through every status answer.

- Before Start: /api/status answers "setup" (no rows yet, the drives).
- Tape: COBRA.tap (oric-soft's COBRA, MD5 c6f20d19b5ea085812722f16ed777541;
  a file of its name already on the card is used: an upload over a tape in
  the drive gets 409) in real time; the setup screen opened 60, 150 and 250 s
  into the load and held ~15 s: the frame count and the tape's place must
  not move meanwhile, the status answer "paused" with CAPS as before, Back
  go on from there, the tape reach its end.
- Disk: PAUSE.dsk, Sedoric 3's disk (oric-soft's sedoric3.zip) with K.B2 and
  DEMO.COM deleted (DEL: 315 sectors free; MD5
  16f411217666dc8068aadf23facc8c6a), offered in A: (the Microdisc switched
  on), a BASIC loop saving and loading 8 KB 30 times (the controller busy
  96% of the time), the setup screen opened 40, 75 and 110 s after RUN: the
  controller's command frozen while paused. The image read back must be the
  host's after the same loop byte for byte (d3986359a3dc5de830178ff574e45e5f)
  and hold the pattern's 32 sectors; <out>/disk-end.ppm shows MATCH 4096.

The drives are put back as they were, the uploaded disk deleted, the Tape
row Fast and the Microdisc off (the defaults). Tab5 only: the MaTouch's
setup screen has other places (CLAUDE.md) and its UART console resets it
when opened.
"""
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, '..', 'esp32emu', 'tools'))
import emu_console  # noqa: E402

PORT, IP, TAPE, DISK, OUT = sys.argv[1:6] if len(sys.argv) >= 6 else sys.exit(__doc__)
PARTS = sys.argv[6:] or ['tape', 'disk']
BASE = 'http://' + IP
HOST_IMAGE_MD5 = 'd3986359a3dc5de830178ff574e45e5f'
CORNER, BACK = 't 1265 15 2600', 't 1065 637'                  # the setup corner (held), Start/Restart/Back
ATMOS, TAPE_FAST, TAPE_REAL, DISC_OFF = (426, 227), (426, 298), (781, 298), (426, 369)
B64 = re.compile(rb'[A-Za-z0-9+/=]{60,}')
os.makedirs(OUT, exist_ok=True)
MAIN = open(OUT + '/main.log', 'a')
RESULTS = []
UPTIME = [0]


def log(*a):
    s = time.strftime('%H:%M:%S ') + ' '.join(str(x) for x in a)
    print(s, flush=True)
    MAIN.write(s + '\n')
    MAIN.flush()


def result(what, ok, detail=''):
    RESULTS.append((what, ok, detail))
    log('%s %s: %s' % ('OK  ' if ok else 'FAIL', what, detail))


class Console:
    """the port read all the time by a thread (into a buffer and console.log)"""

    def __init__(self):
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.out = open(OUT + '/console.log', 'a')
        self.open()
        threading.Thread(target=self.reader, daemon=True).start()

    def open(self):
        for _ in range(300):
            try:
                self.port = emu_console.open_port(PORT)
                return
            except Exception:
                time.sleep(0.2)
        sys.exit('no console port')

    def reader(self):
        pending = b''
        while True:
            try:
                data = self.port.read(65536)
            except Exception as e:      # (the chip reset: its USB port goes and comes back)
                self.out.write(time.strftime('%H:%M:%S ') + '[port lost: %s; reopening]\n' % e)
                self.out.flush()
                time.sleep(0.5)
                try:
                    self.port.close()
                except Exception:
                    pass
                self.open()
                continue
            if not data:
                continue
            with self.lock:
                self.buf += data
            pending += data
            *lines, pending = pending.split(b'\n')
            for line in lines:
                if not B64.fullmatch(line.strip()):
                    self.out.write(time.strftime('%H:%M:%S ') + line.decode(errors='replace').rstrip() + '\n')
            self.out.flush()

    def send(self, cmd):
        with self.lock:
            mark = len(self.buf)
        for _ in range(3):
            try:
                self.port.write((cmd + '\n').encode())
                break
            except Exception:
                time.sleep(1)
        return mark

    def wait_for(self, mark, pattern, timeout):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                m = re.search(pattern, bytes(self.buf[mark:]))
            if m:
                return m
            time.sleep(0.05)
        return None

    def info(self):
        """the console's i: frames, the tape's place, the WD1793's command/status, track, sector"""
        m = self.wait_for(self.send('i'), rb'EMUINFO ([^\n]*)\n', 5)
        if not m:
            return None
        s = m.group(1).decode(errors='replace').strip()
        f = {'line': s, 'busy': s.endswith(' busy'), 'playing': ' playing' in s}
        mm = re.search(r'frames (\d+)', s)
        f['frames'] = int(mm.group(1)) if mm else -1
        mm = re.search(r'tape (\d+)/(\d+)', s)
        f['tape'] = (int(mm.group(1)), int(mm.group(2))) if mm else (0, 0)
        mm = re.search(r'fdc (\S+ t\d+ s\d+ \S+)', s)
        f['fdc'] = mm.group(1) if mm else None
        return f

    def typed(self, text, seconds=60):
        self.send('T ' + text)
        m = self.wait_for(self.send('u %d' % seconds), rb'(typed|no typing|still typing[^\n]*)\n', seconds + 10)
        return m.group(1).decode() if m else None

    def screen(self, path):
        """the machine's picture (s), or the panel (L) for a name ending -lcd.ppm, as a PPM"""
        mark = self.send('L' if path.endswith('-lcd.ppm') else 's')
        if not self.wait_for(mark, rb'EMUSCREEN END', 90):
            log('no screen for', path)
            return None
        with self.lock:
            data = bytes(self.buf[mark:])
        w = h = None
        rep, chunks = 1, []
        for line in data.split(b'\n'):
            line = line.strip()
            if line.startswith(b'EMUSCREEN END'):
                break
            if line.startswith(b'EMUSCREEN '):
                fields = line.split()[1:]
                w, h = int(fields[0]), int(fields[1])
                rep = int(fields[2]) if len(fields) > 2 else 1
                chunks = []
            elif w and emu_console.BASE64_LINE.fullmatch(line):
                chunks.append(emu_console.base64.b64decode(line))
        px = b''.join(chunks)
        if w is None or len(px) != w * h * 2:
            log('screen incomplete for', path)
            return None
        rgb = bytearray()
        for i in range(0, len(px), 2):
            p = (px[i] << 8) | px[i + 1]
            r, g, b = p >> 11, (p >> 5) & 0x3F, p & 0x1F
            rgb += bytes(((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)))
        rows = [rgb[y * w * 3:(y + 1) * w * 3] for y in range(h) for _ in range(rep)]
        with open(path, 'wb') as f:
            f.write(b'P6\n%d %d\n255\n' % (w, len(rows)) + b''.join(rows))
        return path


def http(method, path, data=None, timeout=30):
    req = urllib.request.Request(BASE + path, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return None, str(e).encode()


def status():
    code, body = http('GET', '/api/status', timeout=10)
    if code != 200:
        return None
    try:
        st = json.loads(body)
    except ValueError:
        log('status: not JSON (%d bytes)' % len(body))
        return None
    up = st.get('board', {}).get('uptime', 0)
    if up < UPTIME[0]:
        result('no reset', False, 'uptime went from %d to %d s' % (UPTIME[0], up))
    UPTIME[0] = up
    return st


def row(st, key):
    for k, v in ((st or {}).get('machine', {}).get('rows') or []):
        if k == key:
            return re.sub('<[^>]*>', '', v)
    return None


def caps(st):
    m = re.search(r'CAPS (on|off)', row(st, 'Keyboard') or '')
    return m.group(1) if m else None


def drive(st, label):
    for d in (st or {}).get('drives', []):
        if d.get('label') == label:
            return d
    return {}


def card():
    code, body = http('GET', '/api/disks')
    return json.loads(body).get('disks', []) if code == 200 else []


def wait_state(want, timeout):
    end = time.time() + timeout
    while time.time() < end:
        st = status()
        if st and st['machine']['state'] == want:
            return st
        time.sleep(0.3)
    return None


def tap(con, *places):
    for x, y in places:
        con.send('t %d %d' % (x, y))
        time.sleep(0.8)


def pause_check(con, what, kind, lcd=False):
    """the setup screen opened, ~10 s of status answers, Back: the machine still while it's up, on after"""
    before, st0 = con.info(), status()
    con.send(CORNER)
    st = wait_state('paused', 10)
    if not st:
        result(what, False, 'the setup screen never paused the machine (%s)' % (con.info() or {}).get('line'))
        return None
    a = con.info()
    shot = con.screen('%s/%s-lcd.ppm' % (OUT, what.replace(' ', '-'))) if lcd else None
    polls, capses = [], []
    for _ in range(4):
        time.sleep(2)
        s = status()
        polls.append(s['machine']['state'] if s else 'no answer')
        capses.append(caps(s))
    b = con.info()
    con.send(BACK)
    st2 = wait_state('running', 10)
    time.sleep(4)
    c = con.info()
    key = 'tape' if kind == 'tape' else 'fdc'
    frozen = bool(a and b) and a['frames'] == b['frames'] and a[key] == b[key] and a['busy'] == b['busy']
    moved = bool(b and c) and c['frames'] > b['frames'] + 100 and \
        (c['tape'][0] > b['tape'][0] if kind == 'tape' else (c['fdc'] != b['fdc'] or c['busy']))
    ok = bool(st2) and frozen and moved and polls == ['paused'] * 4 and caps(st0) is not None and \
        capses == [caps(st0)] * 4
    result(what, ok, 'before %s | paused %s | 10 s later %s | after Back %s | polls %s, CAPS before %s, '
           'paused %s | %s | drive: %s%s' % (
               (before or {}).get('line'), (a or {}).get('line'), (b or {}).get('line'), (c or {}).get('line'),
               polls, caps(st0), capses, row(st, 'Cassette' if kind == 'tape' else 'Microdisc'),
               drive(st, 'Tape' if kind == 'tape' else 'A:').get('detail'), ' | ' + shot if shot else ''))
    return a


def upload(path):
    """the card's file of that name (any case) if it's there with the same bytes' count, else uploaded"""
    name, data = os.path.basename(path), open(path, 'rb').read()
    for d in card():
        if d['name'].lower() == name.lower() and d.get('size') == len(data):
            code, have = http('GET', '/disks/' + d['name'], timeout=120)
            if code == 200 and hashlib.md5(have).hexdigest() == hashlib.md5(data).hexdigest():
                log('on the card already:', d['name'])
                return d['name'], False
    code, _ = http('PUT', '/disks/' + name, data, timeout=120)
    log('uploaded', name, code)
    return name, code in (200, 201)


def tape_part(con, tape):
    for n in (2, 3):
        http('DELETE', '/api/drive/%d' % n)
    if status()['machine']['state'] == 'setup':
        http('PUT', '/api/drive/1', tape.encode())
    else:
        con.send(CORNER)
        wait_state('paused', 10)
    tap(con, ATMOS, TAPE_REAL, DISC_OFF)
    con.send(BACK)                                  # (Start, or Restart: a choice changed)
    wait_state('running', 20)
    time.sleep(6)
    if drive(status(), 'Tape').get('name') != tape:
        log('tape in:', http('PUT', '/api/drive/1', tape.encode()))
    st = status()
    log('running:', row(st, 'Cassette'), '| CAPS', caps(st), '| tape', drive(st, 'Tape'))
    con.send('W')
    time.sleep(1)
    log('CLOAD:', con.typed('CLOAD""\\n'))
    t0 = time.time()
    log('loading from', (con.info() or {}).get('line'))
    for i, at in enumerate((60, 150, 250)):
        while time.time() < t0 + at:
            time.sleep(1)
        pause_check(con, 'tape pause %d' % (i + 1), 'tape', lcd=(i == 0))
    end, last = time.time() + 400, None
    while time.time() < end:
        last = con.info()
        if last and last['tape'][0] >= last['tape'][1] > 0 and not last['playing']:
            break
        time.sleep(5)
    log('tape done at', last and last['line'], 'after %.0f s' % (time.time() - t0))
    time.sleep(30)
    con.screen(OUT + '/cobra-end.ppm')
    result('the tape loaded through the pauses', bool(last and last['tape'][0] >= last['tape'][1] > 0),
           '%s | tape %s' % (last and last['line'], drive(status(), 'Tape').get('detail')))


def disk_part(con, disk):
    http('DELETE', '/api/drive/1')
    log('A:', http('PUT', '/api/drive/2', disk.encode()))
    st = status()
    if not row(st, 'Microdisc'):
        log('offers', st.get('offers'), '-> take:', http('POST', '/api/drive/2/offer'))
        time.sleep(5)
        if status()['machine']['state'] == 'setup':     # (taken before the first Start: Start now)
            con.send(BACK)
        st = wait_state('running', 20)
    log('Microdisc:', row(st, 'Microdisc'), '| A:', drive(st, 'A:'), '| CAPS', caps(st))
    time.sleep(8)
    log('Return:', con.typed('\\n'))                # (Sedoric's start)
    time.sleep(3)
    for line in ('10 FOR A=#5000 TO #6FFF STEP 2:DOKE A,A:NEXT\\n',
                 '20 FOR I=1 TO 30:SAVEO "BIG",A#5000,E#6FFF:LOAD "BIG":PRINT I;:NEXT\\n',
                 '30 S=0:FOR A=#5000 TO #6FFF STEP 2:S=S-(DEEK(A)=A):NEXT:PRINT "MATCH";S\\n'):
        log('typed:', con.typed(line))
    log('RUN:', con.typed('RUN\\n'))
    t0 = time.time()
    busy = []
    for i, at in enumerate((40, 75, 110)):
        while time.time() < t0 + at:
            time.sleep(0.5)
        a = pause_check(con, 'disk pause %d' % (i + 1), 'disk', lcd=(i == 0))
        busy.append(bool(a and a['busy']))
    result('a pause caught the controller mid-command', any(busy), 'busy at each pause: %s' % busy)
    while time.time() < t0 + 230:
        time.sleep(2)
    idle_since, prev, end = None, None, time.time() + 120   # the loop's end: the controller still for 10 s
    while time.time() < end:
        f = con.info()
        if f and not f['busy'] and f['fdc'] == prev:
            idle_since = idle_since or time.time()
            if time.time() - idle_since > 10:
                break
        else:
            idle_since = None
        prev = f and f['fdc']
        time.sleep(1)
    con.screen(OUT + '/disk-end.ppm')
    log('after the loop:', drive(status(), 'A:'))
    log('eject A:', http('DELETE', '/api/drive/2'))
    time.sleep(3)
    code, raw = http('GET', '/disks/' + disk, timeout=120)
    open(OUT + '/board.dsk', 'wb').write(raw)
    pat = b''.join(a.to_bytes(2, 'little') for a in range(0x5000, 0x7000, 2))
    sectors = sum(1 for i in range(0, len(pat), 256) if pat[i:i + 256] in raw)
    md5 = hashlib.md5(raw).hexdigest()
    result('the image read back', code == 200 and md5 == HOST_IMAGE_MD5 and sectors == 32,
           'HTTP %s, %d bytes, MD5 %s (the host\'s %s), the pattern\'s sectors %d of 32' % (
               code, len(raw), md5, 'the same' if md5 == HOST_IMAGE_MD5 else 'NOT the same', sectors))


def main():
    con = Console()
    log('console open; parts', PARTS)
    st = wait_state('setup', 60) or status()
    log('board', st and st['machine']['name'], st and st['machine']['state'], 'uptime', UPTIME[0])
    before = {d['drive']: d['name'] for d in card() if d.get('drive')}
    log('drives before', before)
    if st and st['machine']['state'] == 'setup':
        tap(con, ATMOS)                                     # (a touch: a countdown stops)
        answers = [status() for _ in range(3)]
        result('status before Start', all(a and a['machine']['state'] == 'setup' and 'rows' not in a['machine']
                                          and a.get('drives') for a in answers),
               '%s; drives %s' % ([a and a['machine']['state'] for a in answers],
                                  [d.get('label') for d in (answers[-1] or {}).get('drives', [])]))
    tape, _ = upload(TAPE)
    disk, disk_uploaded = upload(DISK)
    if 'tape' in PARTS:
        tape_part(con, tape)
    if 'disk' in PARTS:
        disk_part(con, disk)

    for n, label in ((1, 'Tape'), (2, 'A:'), (3, 'B:')):
        http('DELETE', '/api/drive/%d' % n)
        if before.get(label):
            http('PUT', '/api/drive/%d' % n, before[label].encode())
    if disk_uploaded:
        http('DELETE', '/disks/' + disk)
    con.send(CORNER)
    wait_state('paused', 10)
    tap(con, TAPE_FAST, DISC_OFF)
    con.send(BACK)
    st = wait_state('running', 20)
    log('put back:', [(d['label'], d['name']) for d in (st or {}).get('drives', [])], row(st, 'Cassette'))
    lines = [line for line in open(OUT + '/console.log', errors='replace')
             if re.search(r'reset reason|rst:|Guru|panic|abort|ESP-ROM', line)]
    log('console: %d boot/reset/panic lines' % len(lines), ''.join(lines)[-2000:])
    result('no reset', not lines and all(r[0] != 'no reset' for r in RESULTS), 'uptime at the end %d s' % UPTIME[0])
    log('SUMMARY: %d of %d right' % (sum(1 for r in RESULTS if r[1]), len(RESULTS)))
    for r in RESULTS:
        log('  %s %s' % ('ok  ' if r[1] else 'FAIL', r[0]))
    json.dump(RESULTS, open(OUT + '/results.json', 'w'), indent=1)
    return 0 if all(r[1] for r in RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
