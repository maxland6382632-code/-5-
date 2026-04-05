import os
import gzip
import time
import json
import shutil
import sqlite3
import subprocess
import threading
from datetime import datetime, timedelta
from functools import wraps
from xml.etree.ElementTree import Element, SubElement, tostring

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, send_from_directory, Response, jsonify
)
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = 'tv-translator-secret-key-9f8a7b6c'

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app.config['UPLOAD_FOLDER'] = os.path.join(BASE_DIR, 'uploads', 'logos')
app.config['STREAMS_FOLDER'] = os.path.join(BASE_DIR, 'streams')
app.config['DB_PATH'] = os.path.join(BASE_DIR, 'channels.db')
app.config['PASSWORD'] = 'Bibizyanka'
app.config['ALLOWED_EXTENSIONS'] = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['STREAMS_FOLDER'], exist_ok=True)


def read_cpu_times():
    try:
        with open('/proc/stat') as f:
            line = f.readline()
        parts = line.split()
        values = [int(x) for x in parts[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(values)
        busy = total - idle
        return busy, total
    except Exception:
        return 0, 1


def get_cpu_percent():
    b1, t1 = read_cpu_times()
    time.sleep(0.3)
    b2, t2 = read_cpu_times()
    dt = t2 - t1
    db = b2 - b1
    if dt <= 0:
        return 0.0
    return round(db / dt * 100, 1)


def get_memory_info():
    info = {}
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                parts = line.split()
                key = parts[0].rstrip(':')
                val = int(parts[1])
                info[key] = val
    except Exception:
        return {'percent': 0, 'used_gb': 0, 'total_gb': 0}

    total = info.get('MemTotal', 1)
    available = info.get('MemAvailable', info.get('MemFree', 0))
    used = total - available
    return {
        'percent': round(used / total * 100, 1),
        'used_gb': round(used / 1048576, 2),
        'total_gb': round(total / 1048576, 2),
    }


def get_disk_info():
    try:
        st = os.statvfs('/')
        total = st.f_frsize * st.f_blocks
        free = st.f_frsize * st.f_bavail
        used = total - free
        return {
            'percent': round(used / total * 100, 1) if total else 0,
            'used_gb': round(used / 1073741824, 2),
            'total_gb': round(total / 1073741824, 2),
        }
    except Exception:
        return {'percent': 0, 'used_gb': 0, 'total_gb': 0}


def get_system_status():
    cpu = get_cpu_percent()
    mem = get_memory_info()
    disk = get_disk_info()
    return {
        'cpu': cpu,
        'mem_percent': mem['percent'],
        'mem_used': mem['used_gb'],
        'mem_total': mem['total_gb'],
        'disk_percent': disk['percent'],
        'disk_used': disk['used_gb'],
        'disk_total': disk['total_gb'],
    }


def get_db():
    db = sqlite3.connect(app.config['DB_PATH'])
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    return db


def init_db():
    db = get_db()

    db.executescript('''
        CREATE TABLE IF NOT EXISTS channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            logo_filename TEXT,
            ticker_enabled INTEGER DEFAULT 0,
            ticker_text TEXT DEFAULT '',
            countdown_enabled INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS schedule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            m3u8_url TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            duration_seconds INTEGER DEFAULT 0,
            FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE
        );
    ''')
    db.commit()

    existing = [r['name'] for r in db.execute("PRAGMA table_info(channels)").fetchall()]
    if 'ticker_enabled' not in existing:
        db.execute("ALTER TABLE channels ADD COLUMN ticker_enabled INTEGER DEFAULT 0")
    if 'ticker_text' not in existing:
        db.execute("ALTER TABLE channels ADD COLUMN ticker_text TEXT DEFAULT ''")
    if 'countdown_enabled' not in existing:
        db.execute("ALTER TABLE channels ADD COLUMN countdown_enabled INTEGER DEFAULT 0")

    existing2 = [r['name'] for r in db.execute("PRAGMA table_info(schedule)").fetchall()]
    if 'duration_seconds' not in existing2:
        db.execute("ALTER TABLE schedule ADD COLUMN duration_seconds INTEGER DEFAULT 0")

    db.commit()
    db.close()


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper


def parse_dt(s):
    return datetime.strptime(s, '%Y-%m-%dT%H:%M')


def format_seconds_hms(total):
    total = max(0, int(total))
    h = total // 3600
    m = (total % 3600) // 60
    sec = total % 60
    return f'{h:02d}:{m:02d}:{sec:02d}'


def escape_drawtext(text):
    if text is None:
        return ''
    text = text.replace('\\', r'\\')
    text = text.replace(':', r'\:')
    text = text.replace("'", r"\'")
    text = text.replace('%', r'\%')
    text = text.replace('[', r'\[')
    text = text.replace(']', r'\]')
    text = text.replace(',', r'\,')
    return text


def ffprobe_duration_seconds(url):
    try:
        cmd = [
            'ffprobe',
            '-v', 'quiet',
            '-print_format', 'json',
            '-show_format',
            '-show_streams',
            url
        ]
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, timeout=20)
        data = json.loads(out.decode('utf-8', errors='ignore'))

        duration = None

        if 'format' in data and data['format'].get('duration'):
            duration = float(data['format']['duration'])

        if not duration:
            for s in data.get('streams', []):
                if s.get('duration'):
                    duration = float(s['duration'])
                    break

        if duration and duration > 0:
            return int(duration)
    except Exception as e:
        print('ffprobe duration error:', e)

    return 0


class StreamManager:
    def __init__(self, flask_app):
        self.app = flask_app
        self.processes = {}
        self.current_program = {}
        self.lock = threading.Lock()
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while self._running:
            try:
                with self.app.app_context():
                    self._tick()
            except Exception as exc:
                print('[StreamManager] error:', exc)
            time.sleep(5)

    def _tick(self):
        db = get_db()
        now = datetime.now().strftime('%Y-%m-%dT%H:%M')

        for ch in db.execute('SELECT * FROM channels').fetchall():
            cid = ch['id']

            prog = db.execute(
                'SELECT * FROM schedule '
                'WHERE channel_id=? AND start_time<=? AND end_time>? '
                'ORDER BY start_time LIMIT 1',
                (cid, now, now)
            ).fetchone()

            if prog:
                if self.current_program.get(cid) != prog['id']:
                    self.stop_stream(cid)
                    self._start(cid, prog, ch)
                    with self.lock:
                        self.current_program[cid] = prog['id']
                elif not self._alive(cid):
                    self._start(cid, prog, ch)
            else:
                if cid in self.processes:
                    self.stop_stream(cid)
                    with self.lock:
                        self.current_program.pop(cid, None)

        db.close()

    def _build_filter_complex(self, prog, ch):
        chain = []
        current_video = '[0:v]'
        inputs = []

        if ch['logo_filename']:
            logo_path = os.path.join(self.app.config['UPLOAD_FOLDER'], ch['logo_filename'])
            if os.path.isfile(logo_path):
                inputs.extend(['-i', logo_path])
                logo_idx = 1
                chain.append(f'[{logo_idx}:v]scale=120:-1[wm]')
                chain.append(f'{current_video}[wm]overlay=W-w-10:10:format=auto[v1]')
                current_video = '[v1]'

        if ch['ticker_enabled'] and (ch['ticker_text'] or '').strip():
            txt = escape_drawtext(ch['ticker_text'])
            ticker_filter = (
                f"{current_video}drawtext="
                f"text='{txt}':"
                f"x=w-mod(max(t-2\\,0)*(w+tw)/12\\,(w+tw)):"
                f"y=h-th-18:"
                f"fontsize=22:"
                f"fontcolor=white:"
                f"box=1:"
                f"boxcolor=black@0.45:"
                f"boxborderw=6"
                f"[v2]"
            )
            chain.append(ticker_filter)
            current_video = '[v2]'

        if ch['countdown_enabled']:
            try:
                end_dt = parse_dt(prog['end_time'])
                remain = int((end_dt - datetime.now()).total_seconds())
                if remain < 0:
                    remain = 0
            except Exception:
                remain = 0

            countdown_filter = (
                f"{current_video}drawtext="
                f"text='END IN %{{eif\\:{remain}-t\\:d}} s':"
                f"x=12:"
                f"y=h-th-12:"
                f"fontsize=16:"
                f"fontcolor=white:"
                f"box=1:"
                f"boxcolor=black@0.35:"
                f"boxborderw=4"
                f"[v3]"
            )
            chain.append(countdown_filter)
            current_video = '[v3]'

        if chain:
            return inputs, ';'.join(chain), current_video
        return inputs, None, current_video

    def _start(self, channel_id, prog, ch):
        out_dir = os.path.join(self.app.config['STREAMS_FOLDER'], str(channel_id))
        os.makedirs(out_dir, exist_ok=True)

        cmd = ['ffmpeg', '-y', '-re', '-i', prog['m3u8_url']]

        extra_inputs, filter_complex, out_video = self._build_filter_complex(prog, ch)
        cmd += extra_inputs

        if filter_complex:
            cmd += ['-filter_complex', filter_complex, '-map', out_video, '-map', '0:a?']
        else:
            cmd += ['-map', '0:v', '-map', '0:a?']

        cmd += [
            '-c:v', 'libx264', '-preset', 'ultrafast',
            '-tune', 'zerolatency',
            '-c:a', 'aac', '-b:a', '96k',
            '-f', 'hls',
            '-hls_time', '4',
            '-hls_list_size', '6',
            '-hls_flags', 'delete_segments+append_list',
            '-hls_segment_filename', os.path.join(out_dir, 'seg_%05d.ts'),
            os.path.join(out_dir, 'stream.m3u8'),
        ]

        print('[FFmpeg] start ch=', channel_id)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        with self.lock:
            self.processes[channel_id] = proc

    def stop_stream(self, channel_id):
        with self.lock:
            proc = self.processes.pop(channel_id, None)
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        print('[FFmpeg] stop ch=', channel_id)

    def _alive(self, channel_id):
        with self.lock:
            p = self.processes.get(channel_id)
        return p is not None and p.poll() is None

    def get_status(self, channel_id):
        return 'running' if self._alive(channel_id) else 'stopped'

    def stop_all(self):
        self._running = False
        for cid in list(self.processes):
            self.stop_stream(cid)


stream_manager = None


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        if request.form.get('password') == app.config['PASSWORD']:
            session['logged_in'] = True
            return redirect(url_for('channels_page'))
        flash('Неверный пароль', 'error')
    return render_template('login.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/')
@login_required
def index():
    return redirect(url_for('channels_page'))


@app.route('/create_channel', methods=['GET', 'POST'])
@login_required
def create_channel():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        ticker_enabled = 1 if request.form.get('ticker_enabled') == '1' else 0
        ticker_text = request.form.get('ticker_text', '').strip()
        countdown_enabled = 1 if request.form.get('countdown_enabled') == '1' else 0

        if not name:
            flash('Укажите название канала', 'error')
            return render_template('create_channel.html')

        logo_filename = None
        f = request.files.get('logo')
        if f and f.filename:
            ext = f.filename.rsplit('.', 1)[-1].lower()
            if ext in app.config['ALLOWED_EXTENSIONS']:
                logo_filename = '{}_{}.{}'.format(
                    secure_filename(name),
                    int(time.time()),
                    ext
                )
                f.save(os.path.join(app.config['UPLOAD_FOLDER'], logo_filename))

        db = get_db()
        db.execute(
            'INSERT INTO channels (name, logo_filename, ticker_enabled, ticker_text, countdown_enabled) '
            'VALUES (?,?,?,?,?)',
            (name, logo_filename, ticker_enabled, ticker_text, countdown_enabled)
        )
        db.commit()
        db.close()

        flash('Канал «{}» создан'.format(name), 'success')
        return redirect(url_for('channels_page'))

    return render_template('create_channel.html')


@app.route('/channel/<int:cid>/settings', methods=['POST'])
@login_required
def update_channel_settings(cid):
    ticker_enabled = 1 if request.form.get('ticker_enabled') == '1' else 0
    ticker_text = request.form.get('ticker_text', '').strip()
    countdown_enabled = 1 if request.form.get('countdown_enabled') == '1' else 0

    db = get_db()
    db.execute(
        'UPDATE channels SET ticker_enabled=?, ticker_text=?, countdown_enabled=? WHERE id=?',
        (ticker_enabled, ticker_text, countdown_enabled, cid)
    )
    db.commit()
    db.close()

    if stream_manager:
        stream_manager.stop_stream(cid)

    flash('Настройки канала обновлены', 'success')
    return redirect(url_for('channel_schedule', cid=cid))


@app.route('/channels')
@login_required
def channels_page():
    db = get_db()
    rows = db.execute('SELECT * FROM channels ORDER BY created_at DESC').fetchall()
    now = datetime.now().strftime('%Y-%m-%dT%H:%M')

    channels = []
    for r in rows:
        d = dict(r)
        d['status'] = stream_manager.get_status(r['id']) if stream_manager else 'stopped'
        cur = db.execute(
            'SELECT title FROM schedule WHERE channel_id=? AND start_time<=? AND end_time>?',
            (r['id'], now, now)
        ).fetchone()
        d['now_playing'] = cur['title'] if cur else '—'
        channels.append(d)

    db.close()
    return render_template('channels.html', channels=channels)


@app.route('/channel/<int:cid>')
@login_required
def channel_schedule(cid):
    db = get_db()
    ch = db.execute('SELECT * FROM channels WHERE id=?', (cid,)).fetchone()
    if not ch:
        flash('Канал не найден', 'error')
        return redirect(url_for('channels_page'))

    sched = db.execute(
        'SELECT * FROM schedule WHERE channel_id=? ORDER BY start_time',
        (cid,)
    ).fetchall()

    db.close()
    status = stream_manager.get_status(cid) if stream_manager else 'stopped'
    return render_template(
        'channel_schedule.html',
        channel=ch,
        schedule=sched,
        status=status
    )


@app.route('/channel/<int:cid>/probe_duration', methods=['POST'])
@login_required
def probe_duration(cid):
    m3u8_url = request.form.get('m3u8_url', '').strip()
    start_time = request.form.get('start_time', '').strip()

    if not m3u8_url or not start_time:
        return jsonify({'ok': False, 'error': 'Нужны m3u8_url и start_time'})

    duration = ffprobe_duration_seconds(m3u8_url)
    if duration <= 0:
        return jsonify({'ok': False, 'error': 'Не удалось определить длительность потока'})

    try:
        start_dt = parse_dt(start_time)
    except Exception:
        return jsonify({'ok': False, 'error': 'Неверный формат start_time'})

    end_dt = start_dt + timedelta(seconds=duration)

    return jsonify({
        'ok': True,
        'duration_seconds': duration,
        'duration_hms': format_seconds_hms(duration),
        'end_time': end_dt.strftime('%Y-%m-%dT%H:%M')
    })


@app.route('/channel/<int:cid>/add', methods=['POST'])
@login_required
def add_program(cid):
    title = request.form.get('title', '').strip()
    url = request.form.get('m3u8_url', '').strip()
    start = request.form.get('start_time', '').strip()
    end = request.form.get('end_time', '').strip()
    auto_duration = 1 if request.form.get('auto_duration') == '1' else 0

    if not title or not url or not start:
        flash('Заполните название, поток и время начала', 'error')
        return redirect(url_for('channel_schedule', cid=cid))

    try:
        start_dt = parse_dt(start)
    except Exception:
        flash('Неверный формат времени начала', 'error')
        return redirect(url_for('channel_schedule', cid=cid))

    duration_seconds = 0

    if auto_duration and not end:
        duration_seconds = ffprobe_duration_seconds(url)
        if duration_seconds <= 0:
            flash('Не удалось определить длительность автоматически. Укажите время конца вручную.', 'error')
            return redirect(url_for('channel_schedule', cid=cid))
        end_dt = start_dt + timedelta(seconds=duration_seconds)
        end = end_dt.strftime('%Y-%m-%dT%H:%M')

    if not end:
        flash('Укажите время конца или включите автоопределение', 'error')
        return redirect(url_for('channel_schedule', cid=cid))

    try:
        end_dt = parse_dt(end)
    except Exception:
        flash('Неверный формат времени конца', 'error')
        return redirect(url_for('channel_schedule', cid=cid))

    if end_dt <= start_dt:
        flash('Время конца должно быть больше времени начала', 'error')
        return redirect(url_for('channel_schedule', cid=cid))

    if duration_seconds <= 0:
        duration_seconds = int((end_dt - start_dt).total_seconds())

    db = get_db()
    db.execute(
        'INSERT INTO schedule (channel_id, title, m3u8_url, start_time, end_time, duration_seconds) '
        'VALUES (?,?,?,?,?,?)',
        (cid, title, url, start, end, duration_seconds)
    )
    db.commit()
    db.close()

    flash('«{}» добавлено в расписание'.format(title), 'success')
    return redirect(url_for('channel_schedule', cid=cid))


@app.route('/channel/<int:cid>/del/<int:pid>', methods=['POST'])
@login_required
def del_program(cid, pid):
    db = get_db()
    db.execute('DELETE FROM schedule WHERE id=? AND channel_id=?', (pid, cid))
    db.commit()
    db.close()
    flash('Программа удалена', 'success')
    return redirect(url_for('channel_schedule', cid=cid))


@app.route('/channel/<int:cid>/delete', methods=['POST'])
@login_required
def delete_channel(cid):
    if stream_manager:
        stream_manager.stop_stream(cid)

    db = get_db()
    ch = db.execute('SELECT * FROM channels WHERE id=?', (cid,)).fetchone()

    if ch and ch['logo_filename']:
        p = os.path.join(app.config['UPLOAD_FOLDER'], ch['logo_filename'])
        if os.path.exists(p):
            os.remove(p)

    sdir = os.path.join(app.config['STREAMS_FOLDER'], str(cid))
    if os.path.isdir(sdir):
        shutil.rmtree(sdir)

    db.execute('DELETE FROM schedule WHERE channel_id=?', (cid,))
    db.execute('DELETE FROM channels WHERE id=?', (cid,))
    db.commit()
    db.close()

    flash('Канал удалён', 'success')
    return redirect(url_for('channels_page'))


@app.route('/status')
@login_required
def status_page():
    return render_template('status.html')


@app.route('/api/status')
@login_required
def api_status():
    data = get_system_status()

    db = get_db()
    chs = db.execute('SELECT id, name FROM channels').fetchall()
    db.close()

    ch_list = []
    for c in chs:
        ch_list.append({
            'id': c['id'],
            'name': c['name'],
            'status': stream_manager.get_status(c['id']) if stream_manager else 'stopped'
        })

    data['channels'] = ch_list
    return jsonify(data)


@app.route('/epg')
@login_required
def epg_page():
    db = get_db()
    chs = db.execute('SELECT * FROM channels').fetchall()

    data = []
    for c in chs:
        s = db.execute(
            'SELECT * FROM schedule WHERE channel_id=? ORDER BY start_time',
            (c['id'],)
        ).fetchall()
        data.append({
            'channel': dict(c),
            'schedule': [dict(x) for x in s]
        })

    db.close()

    base = request.host_url.rstrip('/')
    return render_template(
        'epg.html',
        channels_data=data,
        epg_url=base + '/epg.xml.gz',
        m3u_url=base + '/playlist.m3u'
    )


@app.route('/epg.xml.gz')
def epg_xml_gz():
    db = get_db()
    chs = db.execute('SELECT * FROM channels').fetchall()
    base = request.host_url.rstrip('/')

    tv = Element('tv')
    tv.set('generator-info-name', 'TV-Translator')

    for c in chs:
        ce = SubElement(tv, 'channel')
        ce.set('id', 'ch{}'.format(c['id']))

        dn = SubElement(ce, 'display-name')
        dn.set('lang', 'ru')
        dn.text = c['name']

        if c['logo_filename']:
            ic = SubElement(ce, 'icon')
            ic.set('src', '{}/logos/{}'.format(base, c['logo_filename']))

    for c in chs:
        for s in db.execute(
            'SELECT * FROM schedule WHERE channel_id=? ORDER BY start_time',
            (c['id'],)
        ):
            pe = SubElement(tv, 'programme')
            try:
                st = datetime.strptime(s['start_time'], '%Y-%m-%dT%H:%M')
                et = datetime.strptime(s['end_time'], '%Y-%m-%dT%H:%M')
            except ValueError:
                continue

            pe.set('start', st.strftime('%Y%m%d%H%M%S +0000'))
            pe.set('stop', et.strftime('%Y%m%d%H%M%S +0000'))
            pe.set('channel', 'ch{}'.format(c['id']))

            t = SubElement(pe, 'title')
            t.set('lang', 'ru')
            t.text = s['title']

    db.close()

    xml_bytes = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        + tostring(tv, encoding='unicode').encode('utf-8')
    )
    gz = gzip.compress(xml_bytes)

    return Response(
        gz,
        mimetype='application/gzip',
        headers={'Content-Disposition': 'attachment; filename=epg.xml.gz'}
    )


@app.route('/playlist.m3u')
def playlist_m3u():
    db = get_db()
    chs = db.execute('SELECT * FROM channels').fetchall()
    db.close()

    base = request.host_url.rstrip('/')
    lines = ['#EXTM3U']

    for c in chs:
        logo = '{}/logos/{}'.format(base, c['logo_filename']) if c['logo_filename'] else ''
        lines.append(
            '#EXTINF:-1 tvg-id="ch{}" tvg-logo="{}" group-title="TV",{}'.format(
                c['id'], logo, c['name']
            )
        )
        lines.append('{}/stream/{}/stream.m3u8'.format(base, c['id']))

    return Response(
        '\n'.join(lines),
        mimetype='audio/x-mpegurl',
        headers={'Content-Disposition': 'inline; filename=playlist.m3u'}
    )


@app.route('/stream/<int:cid>/<path:fname>')
def serve_stream(cid, fname):
    d = os.path.join(app.config['STREAMS_FOLDER'], str(cid))
    return send_from_directory(d, fname)


@app.route('/logos/<path:fname>')
def serve_logo(fname):
    return send_from_directory(app.config['UPLOAD_FOLDER'], fname)


if __name__ == '__main__':
    init_db()
    stream_manager = StreamManager(app)
    try:
        app.run(host='0.0.0.0', port=5000, debug=True)
    finally:
        if stream_manager:
            stream_manager.stop_all()