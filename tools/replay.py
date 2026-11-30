#!/usr/bin/env python3
"""A few of the original-software run's titles as a suite to run again after
a change (tools/replays.json): each under both BASIC ROMs on the host build,
pictures at fixed frames and the run's facts (the files a tape loaded, the
tape's place at the end, the disk controller's commands, writes and errors,
the text screen) against references recorded from a good build.

    replay.py record [name ...]     the references from this build
    replay.py check [name ...]      this build against them

The media are oric-soft.bedroomlan.org's files (not in git) under ORIC_MEDIA
(~/Development/oric-dl), each checked by its MD5; a disk runs from a
scratch copy, written by one run and read by the next (a new session). The
references go to <media>/replays/ref, a check's pictures to
<media>/replays/check. HOST is the host build (components/oric/host/build/
oric_host). A picture compares exactly; one that differs says how many of
its 8 x 8 blocks do. A run's "expect" must be a line of the text screen
(the program's output, not the typed line holding it). Needs Pillow.
"""
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageChops

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEDIA = os.environ.get('ORIC_MEDIA', os.path.expanduser('~/Development/oric-dl'))
HOST = os.environ.get('HOST', ROOT + '/components/oric/host/build/oric_host')
SPEC = json.load(open(ROOT + '/tools/replays.json'))


def facts(stdout):
    lines = stdout.splitlines()
    f = {'loaded': [l.split('tape: loaded ', 1)[1] for l in lines if 'tape: loaded ' in l],
         'text': [l[1:].rstrip() for l in lines if l.startswith('|')],
         'halted': any('(halted' in l for l in lines)}
    tape = [l for l in lines if l.startswith('frame ') and ' tape ' in l]
    if tape:
        m = re.search(r'tape (\d+/\d+) file (\d+/\d+)', tape[-1])
        f['tape'] = '%s, file %s' % m.groups() if m else tape[-1]
    cmds = [l for l in lines if ': command $' in l]
    if cmds:
        dones = [l for l in lines if ' done, errors $' in l]
        f['disk'] = {'commands': len(cmds),
                     'writes': sum(1 for l in cmds if re.search(r'command \$[AB]', l)),
                     'errors': sum(1 for l in dones if not l.split('errors $')[1].startswith('00'))}
    return f


def run_replay(r, rom_name, mode):
    rom = SPEC['roms'][rom_name]
    out = '%s/replays/%s/%s/%s' % (MEDIA, 'ref' if mode == 'record' else 'check', r['name'], rom_name)
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    medium = None
    if 'tape' in r or 'disk' in r:
        src = MEDIA + '/' + (r.get('tape') or r.get('disk'))
        if not os.path.exists(src) or hashlib.md5(open(src, 'rb').read()).hexdigest() != r['md5']:
            return r['name'], rom_name, None, ['%s missing or not the one recorded (MD5 %s; %s)' % (
                src, r['md5'], r['source'])]
        medium = out + '/medium' + ('.tap' if 'tape' in r else '.dsk')
        shutil.copy(src, medium)
    results = []
    for i, run in enumerate(r['runs']):
        env = dict(os.environ, ORIC_TEXT='1', ORIC_TYPE=run['type'])
        if rom.get('model'):
            env['ORIC_MODEL'] = rom['model']
        if 'tape' in r:
            env.update(ORIC_TAPE=medium, ORIC_TAPE_LOG='1')
            if r.get('realtime'):
                env['ORIC_REALTIME'] = '1'
        elif 'disk' in r:
            env.update(ORIC_MICRODISC=ROOT + '/roms/microdis.rom', ORIC_DISK0=medium, ORIC_DISK_LOG='1')
            if run.get('insert'):
                env['ORIC_INSERT'] = run['insert'].replace('{disk}', medium)
        steps = [c for c in run['checkpoints'] if c != run['frames']]
        if steps:
            env['ORIC_SHOTS'] = str(math.gcd(*steps))
        ppm = '%s/run%d.ppm' % (out, i + 1)
        p = subprocess.run([HOST, ROOT + '/roms/' + rom['rom'], str(run['frames']), ppm], env=env,
                           capture_output=True, text=True, timeout=600)
        open('%s/run%d.log' % (out, i + 1), 'w').write(p.stdout)
        pictures = []
        for c in run['checkpoints']:
            src_ppm = ppm if c == run['frames'] else '%s/run%d-%05d.ppm' % (out, i + 1, c)
            png = '%s/run%d-%05d.png' % (out, i + 1, c)
            Image.open(src_ppm).save(png)
            pictures.append(png)
        for f in os.listdir(out):
            if f.endswith('.ppm'):
                os.remove(os.path.join(out, f))
        fa = facts(p.stdout)
        json.dump(fa, open('%s/run%d.json' % (out, i + 1), 'w'), indent=1)
        results.append((run, pictures, fa))
    return r['name'], rom_name, results, []


def blocks_differing(a, b):
    a, b = Image.open(a).convert('RGB'), Image.open(b).convert('RGB')
    if a.size != b.size:
        return 'another size'
    if ImageChops.difference(a, b).getbbox() is None:
        return None
    n = d = 0
    for y in range(0, a.height, 8):
        for x in range(0, a.width, 8):
            n += 1
            box = (x, y, min(x + 8, a.width), min(y + 8, a.height))
            d += ImageChops.difference(a.crop(box), b.crop(box)).getbbox() is not None
    return '%d%% of its blocks differ' % round(100 * d / n)


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ('record', 'check'):
        sys.exit(__doc__)
    mode, names = sys.argv[1], sys.argv[2:]
    todo = [(r, rom) for r in SPEC['replays'] if not names or r['name'] in names for rom in SPEC['roms']]
    with ThreadPoolExecutor(6) as ex:
        done = list(ex.map(lambda t: run_replay(t[0], t[1], mode), todo))
    ok = True
    for name, rom, results, errors in done:
        if errors:
            print('%-8s BASIC %s: %s' % (name, rom, '; '.join(errors)))
            ok = False
            continue
        for i, (run, pictures, fa) in enumerate(results):
            notes = []
            if run.get('expect') and not any(l.strip() == run['expect'] for l in fa['text']):
                notes.append('"%s" NOT on the screen' % run['expect'])
            elif run.get('expect'):
                notes.append('"%s" on the screen' % run['expect'])
            if fa['halted']:
                notes.append('the CPU halted')
            if mode == 'check':
                ref = '%s/replays/ref/%s/%s' % (MEDIA, name, rom)
                try:
                    rfa = json.load(open('%s/run%d.json' % (ref, i + 1)))
                except OSError:
                    notes.append('NO REFERENCE (record first)')
                    ok = False
                    print('%-8s BASIC %s run %d: %s' % (name, rom, i + 1, '; '.join(notes)))
                    continue
                same = 0
                for png in pictures:
                    diff = blocks_differing('%s/%s' % (ref, os.path.basename(png)), png)
                    if diff:
                        notes.append('frame %s DIFFERENT: %s' % (png[-9:-4].lstrip('0'), diff))
                    else:
                        same += 1
                notes.insert(0, 'pictures %d/%d the same' % (same, len(pictures)))
                for k in sorted(set(fa) | set(rfa)):
                    if fa.get(k) != rfa.get(k):
                        notes.append('%s DIFFERENT (now %s, was %s)' % (
                            k, json.dumps(fa.get(k))[:120], json.dumps(rfa.get(k))[:120]))
                ok = ok and same == len(pictures) and not any('DIFFERENT' in n or 'NOT' in n for n in notes)
            else:
                notes.insert(0, '%d pictures' % len(pictures))
                for k in ('loaded', 'tape', 'disk'):
                    if k in fa:
                        notes.append('%s %s' % (k, json.dumps(fa[k])[:100]))
                ok = ok and not any('NOT' in n for n in notes)
            print('%-8s BASIC %s run %d: %s' % (name, rom, i + 1, '; '.join(notes)))
    print('all right' if ok else 'PROBLEMS')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
