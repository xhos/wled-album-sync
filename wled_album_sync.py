import os
import sys
import time
import base64
import colorsys
import requests
from io import BytesIO
from PIL import Image
from colorthief import ColorThief
import numpy as np
from flask import Flask, request
from threading import Event, Thread
from urllib.parse import urlsplit

def load_env(var):
    val = os.getenv(var)
    if not val:
        print(f"missing env var {var}")
        sys.exit(1)
    return val

def split_urls(val):
    return [url.strip().rstrip('/') for url in val.split(',') if url.strip()]

config = {
    'wled_urls': split_urls(load_env('WLED_URLS')),
    'ledfx_urls': split_urls(os.getenv('LEDFX_URLS', '')),
    'ha_url': os.getenv('HA_URL'),
    'ha_token': os.getenv('HA_TOKEN'),
    'ha_entity': os.getenv('HA_ENTITY'),
    'spotify_client_id': os.getenv('SPOTIFY_CLIENT_ID'),
    'spotify_client_secret': os.getenv('SPOTIFY_CLIENT_SECRET'),
    'spotify_refresh_token': os.getenv('SPOTIFY_REFRESH_TOKEN'),
    'http_port': int(os.getenv('HTTP_PORT', '8080')),
}

token_state = {'token': None, 'expires_at': 0}
sync_state = {'enabled': False}
wake = Event()

app = Flask(__name__)

@app.route('/toggle', methods=['POST'])
def toggle():
    sync_state['enabled'] = not sync_state['enabled']
    wake.set()
    status = 'enabled' if sync_state['enabled'] else 'disabled'
    return {'status': status}, 200

@app.route('/state', methods=['POST'])
def set_state():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get('enabled')) is not bool:
        return {'error': 'enabled must be a boolean'}, 400
    sync_state['enabled'] = data['enabled']
    wake.set()
    return dict(sync_state), 200

@app.route('/status')
def status():
    return {'enabled': sync_state['enabled']}, 200

def get_access_token():
    auth = base64.b64encode(f"{config['spotify_client_id']}:{config['spotify_client_secret']}".encode()).decode()
    resp = requests.post('https://accounts.spotify.com/api/token',
                        headers={'Authorization': f'Basic {auth}'},
                        data={'grant_type': 'refresh_token', 'refresh_token': config['spotify_refresh_token']}, timeout=15)
    resp.raise_for_status()
    return resp.json()['access_token']

def ensure_token():
    now = time.time() * 1000
    if token_state['expires_at'] < now:
        token_state['token'] = get_access_token()
        token_state['expires_at'] = now + (55 * 60 * 1000)
    return token_state['token']

def get_spotify_track():
    if not config['spotify_refresh_token']:
        return None
    token = ensure_token()
    resp = requests.get('https://api.spotify.com/v1/me/player/currently-playing',
                       headers={'Authorization': f'Bearer {token}'}, timeout=15)
    resp.raise_for_status()
    if resp.status_code != 200 or not resp.content:
        return None
    data = resp.json()
    track = data.get('item')
    if not track or not data.get('is_playing'):
        return None
    return {
        'name': track['name'],
        'artist': track['artists'][0]['name'],
        'art': track['album']['images'][0]['url'],
        'id': track['id'],
    }

def get_ha_track():
    if not config['ha_token'] or not config['ha_entity']:
        return None
    resp = requests.get(f"{config['ha_url']}/api/states/{config['ha_entity']}",
                       headers={'Authorization': f"Bearer {config['ha_token']}"}, timeout=15)
    resp.raise_for_status()
    if resp.status_code != 200:
        return None
    data = resp.json()
    if data.get('state') != 'playing':
        return None
    attrs = data.get('attributes', {})
    pic = attrs.get('entity_picture')
    if not pic:
        return None
    art_url = f"{config['ha_url']}{pic}" if pic.startswith('/') else pic
    return {
        'name': attrs.get('media_title', 'Unknown'),
        'artist': attrs.get('media_artist', 'Unknown'),
        'art': art_url,
        'id': f"ha_{attrs.get('media_title')}_{attrs.get('media_artist')}",
        'auth': config['ha_token'],
        'speaker': True,
    }

def download_art(url, token=None):
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    return Image.open(BytesIO(resp.content))

def brightness(c):
    return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]

def saturation(c):
    mx, mn = max(c), min(c)
    return 0 if mx == 0 else (mx - mn) / mx

def vivid(c):
    # muted colors look white on leds: keep the hue, push saturation, max out value
    h, s, _ = colorsys.rgb_to_hsv(*(x / 255 for x in c))
    return tuple(round(x * 255) for x in colorsys.hsv_to_rgb(h, min(1, 0.6 + 0.6 * s), 1))

def hue_distance(c1, c2):
    h1, h2 = (colorsys.rgb_to_hsv(*(x / 255 for x in c))[0] * 360 for c in (c1, c2))
    return min(abs(h1 - h2), 360 - abs(h1 - h2))

def frequency(img, color, tol=30):
    small = img.resize((100, 100))
    if small.mode != 'RGB':
        small = small.convert('RGB')
    pixels = np.array(small)
    diff = np.abs(pixels - color)
    matches = np.all(diff < tol, axis=2)
    return np.sum(matches) / 10000

def extract_colors(img, n=5):
    buf = BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    palette = ColorThief(buf).get_palette(color_count=15, quality=1)
    candidates = []
    for c in palette:
        s = saturation(c)
        f = frequency(img, c)
        if brightness(c) < 20 or s < 0.25 or f < 0.02:
            continue
        candidates.append((c, f * s))
    candidates.sort(key=lambda x: x[1], reverse=True)
    if not candidates:
        return [(80, 80, 80), (180, 180, 180), (80, 80, 80)]
    # shades of one hue count together, so a gradient beats a small solid patch
    groups = []
    for c, score in candidates:
        for group in groups:
            if hue_distance(c, group[0]) < 20:
                group[1] += score
                break
        else:
            groups.append([c, score])
    groups.sort(key=lambda x: x[1], reverse=True)
    return [vivid(c) for c, _ in groups[:n]]

def save_wled(url, saved):
    if url in saved:
        return
    resp = requests.get(f"{url}/json/state", timeout=5)
    resp.raise_for_status()
    before = resp.json()
    saved[url] = {
        'on': before['on'],
        'seg': [{key: before['seg'][0][key] for key in ('id', 'col', 'fx', 'sx', 'ix', 'pal')}],
    }

def turn_on_wled(url):
    # ledfx lights a strip that is off without wled reporting it as on
    requests.post(f"{url}/json/state", json={'on': True}, timeout=5).raise_for_status()

def apply_wled(url, colors, saved):
    # while something streams to the strip, leave it alone and retry once it stops
    info = requests.get(f"{url}/json/info", timeout=5)
    info.raise_for_status()
    if info.json().get('live'):
        return False
    save_wled(url, saved)
    payload = {
        'on': True,
        'transition': 20,
        'seg': [{
            'col': [[c[0], c[1], c[2]] for c in colors[:3]],
            'fx': 46,
            'sx': 128,
            'ix': 200,
            'pal': 0
        }]
    }
    resp = requests.post(f"{url}/json/state", json=payload, timeout=15)
    resp.raise_for_status()
    return True

def ledfx_call(method, url, path, body=None):
    resp = requests.request(method, f"{url}/api/{path}", json=body, timeout=(3, 10))
    resp.raise_for_status()
    return resp.json()

def ledfx_strips(url):
    hosts = {urlsplit(wled).hostname for wled in config['wled_urls']}
    devices = ledfx_call('GET', url, 'devices')['devices']
    return {id for id, device in devices.items() if device['config'].get('ip_address') in hosts}

def touches(virtual, strips):
    return any(segment[0] in strips for segment in virtual['segments'])

def is_scanning(virtual):
    return virtual['active'] and (virtual.get('effect') or {}).get('type') == 'scan'

def start_ledfx(url):
    strips = ledfx_strips(url)
    virtuals = ledfx_call('GET', url, 'virtuals')['virtuals']
    for strip in strips:
        if any(v['active'] and touches(v, {strip}) for v in virtuals.values()):
            continue
        for id, virtual in virtuals.items():
            if virtual['is_device'] != strip:
                continue
            if (virtual.get('effect') or {}).get('type') != 'scan':
                ledfx_call('POST', url, f'virtuals/{id}/effects', {'type': 'scan'})
            ledfx_call('PUT', url, f'virtuals/{id}', {'active': True})

def stop_ledfx(url, saved):
    strips = ledfx_strips(url)
    for id, virtual in ledfx_call('GET', url, 'virtuals')['virtuals'].items():
        if id in saved and is_scanning(virtual):
            ledfx_call('PUT', url, f'virtuals/{id}/effects', {'type': 'scan', 'config': saved[id]})
            del saved[id]
        if virtual['active'] and touches(virtual, strips):
            ledfx_call('PUT', url, f'virtuals/{id}', {'active': False})

def recolor_ledfx(url, colors, saved):
    scan, background = ['#{:02x}{:02x}{:02x}'.format(*map(int, c)) for c in (colors[0], colors[min(1, len(colors) - 1)])]
    wanted = {'color_scan': scan, 'background_color': background}
    for id, virtual in ledfx_call('GET', url, 'virtuals')['virtuals'].items():
        # never touch inactive virtuals, setting an effect would activate them
        if not is_scanning(virtual):
            continue
        current = {key: virtual['effect']['config'].get(key) for key in wanted}
        saved.setdefault(id, current)
        if current != wanted:
            ledfx_call('PUT', url, f'virtuals/{id}/effects', {'type': 'scan', 'config': wanted})

def report_error(source, error):
    # Do not log request bodies, tokens, or artwork URLs.
    response = getattr(error, 'response', None)
    detail = f"HTTP {response.status_code}" if response is not None else type(error).__name__
    print(f"{source}: {detail}; will retry", flush=True)

def get_track():
    for source, getter in [('Home Assistant', get_ha_track), ('Spotify', get_spotify_track)]:
        try:
            track = getter()
        except Exception as error:
            report_error(source, error)
            continue
        if track:
            return track
    return None

def new_state():
    # ledfx maps an instance to whether it was last told to drive the strips
    return {'id': None, 'colors': None, 'pending': set(), 'woken': set(), 'ledfx': {}, 'ledfx_saved': {}, 'wled_saved': {}}

def sync_ledfx(url, state, drive):
    saved = state['ledfx_saved'].setdefault(url, {})
    try:
        if state['ledfx'].get(url) != drive:
            if drive:
                start_ledfx(url)
            else:
                stop_ledfx(url, saved)
            state['ledfx'][url] = drive
        if state['colors']:
            recolor_ledfx(url, state['colors'], saved)
        return drive
    except (requests.ConnectionError, requests.Timeout):
        return False  # the pc is off or ledfx isn't running
    except Exception as error:
        report_error(f'LedFx {url}', error)
        return False

def sync_once(state):
    track = get_track()
    if track and track['id'] != state['id']:
        try:
            colors = extract_colors(download_art(track['art'], track.get('auth')))
            state.update(id=track['id'], colors=colors, pending=set(config['wled_urls']))
            print(f"Syncing {track['name']} - {track['artist']}", flush=True)
        except Exception as error:
            report_error('Artwork', error)
    # ledfx only hears its own pc, so it can't follow what a speaker plays
    drive = not (track and track.get('speaker'))
    driven = False
    for url in config['ledfx_urls']:
        # A request may have been in flight when sync was disabled.
        if not sync_state['enabled']:
            return
        driven = sync_ledfx(url, state, drive) or driven
    if driven:
        # only once, so a strip turned off by hand stays off
        for url in config['wled_urls']:
            if url in state['woken'] or not sync_state['enabled']:
                continue
            try:
                save_wled(url, state['wled_saved'])
                turn_on_wled(url)
                state['woken'].add(url)
            except Exception as error:
                report_error(f'WLED {url}', error)
    if driven or not track:
        return
    for url in sorted(state['pending']):
        if not sync_state['enabled']:
            return
        try:
            if apply_wled(url, state['colors'], state['wled_saved']):
                state['pending'].discard(url)
        except Exception as error:
            report_error(f'WLED {url}', error)

def restore(state):
    for url in list(state['ledfx']):
        try:
            stop_ledfx(url, state['ledfx_saved'].get(url, {}))
        except (requests.ConnectionError, requests.Timeout):
            continue  # ledfx reactivates its virtuals on start, so stop them then
        except Exception as error:
            report_error(f'LedFx {url}', error)
            continue
        del state['ledfx'][url]
        state['ledfx_saved'].pop(url, None)
    for url, before in list(state['wled_saved'].items()):
        try:
            requests.post(f"{url}/json/state", json=before, timeout=5).raise_for_status()
            del state['wled_saved'][url]
        except Exception as error:
            report_error(f'WLED {url}', error)
    state.update(id=None, colors=None, pending=set(), woken=set())

def sync_loop():
    state = new_state()
    while True:
        wake.clear()
        try:
            if sync_state['enabled']:
                sync_once(state)
            else:
                restore(state)
        except Exception as error:
            report_error('Sync', error)
        wake.wait(5)

def main():
    import logging
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    Thread(target=sync_loop, daemon=True).start()
    app.run(host='0.0.0.0', port=config['http_port'], debug=False, use_reloader=False)

if __name__ == '__main__':
    main()
