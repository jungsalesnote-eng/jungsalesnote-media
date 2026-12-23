"""Post a day's kit to Instagram, Threads and YouTube through the official APIs (no browser).

usage:
  python3 publish.py status                         다음 Day 번호, 최근 인스타·스레드 첫 줄(중복 확인용)
  python3 publish.py kit <spec.json> <kit_dir> [--reel <mp4>] [--short <mp4>]
                                                    스펙에서 kit.json을 만든다(카드는 kit_dir/01.jpg~)
  python3 publish.py check <kit.json>               파일·글자 수·해시태그·설정을 검사한다(게시 안 함)
  python3 publish.py post <kit.json> [--only instagram,reel,threads,youtube]
                                                    게시한다. 이미 올린 채널은 건너뛴다(kit_result.json)
  python3 publish.py queue <kit.json> --at "YYYY-MM-DD HH:MM"
                                                    예약(한국 시각). 유튜브는 공식 예약으로 바로 업로드,
                                                    카드·릴스·스레드는 GitHub Actions가 그 시각에 올린다(PC 꺼져도 됨)
  python3 publish.py run-queue                      (GitHub Actions 전용) 시각이 된 예약을 올린다
  python3 publish.py queue-status                   예약 결과를 가져와 기록에 남기고 남은 예약을 보여 준다
  python3 publish.py sync-github-secrets            (운영자가 직접) 클립보드의 GitHub 토큰으로 Actions 비밀값을 넣는다
  python3 publish.py refresh-cloud                  (GitHub Actions 전용, 매주) 스레드 토큰 연장
  python3 publish.py comments [--posts 7]           최근 게시물의 '표현' 댓글 중 답글 없는 것 → comments.json
  python3 publish.py reply <replies.json>           승인된 답글을 단다 [{"comment_id": "...", "text": "..."}]
  python3 publish.py refresh                        인스타·스레드 장기 토큰을 연장한다(50일마다)
  python3 publish.py auth-youtube                   유튜브 업로드 권한을 처음 한 번 받는다(브라우저 동의)
  python3 publish.py set-token threads|instagram [인스타ID]  복사한 토큰을 클립보드에서 읽어 확인·저장한다(화면에 안 나옴)

Secrets: ~/.jungsalesnote/secrets.env (or the path in JUNGSALES_SECRETS). KEY=VALUE per line.
Claude never opens that file and this script never prints token values.
Standard library only (GitHub 비밀값 넣기만 PyNaCl 사용).
"""
import csv, datetime, json, os, pathlib, re, secrets, shutil, subprocess
import sys, time, urllib.error, urllib.parse, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
SECRETS = pathlib.Path(os.environ.get('JUNGSALES_SECRETS', pathlib.Path.home() / '.jungsalesnote' / 'secrets.env'))
IG_VER = 'v23.0'
SUBSCRIBE = 'maily.so/jungsalesnote'
AI_VOICE = '※ 이 영상의 내레이션은 AI 음성(Vrew)으로 만들었습니다.'
NEEDED = {
    'instagram': ['IG_USER_ID', 'IG_ACCESS_TOKEN', 'MEDIA_REPO_DIR', 'MEDIA_BASE_URL'],
    'reel': ['IG_USER_ID', 'IG_ACCESS_TOKEN'],
    'threads': ['THREADS_USER_ID', 'THREADS_ACCESS_TOKEN'],
    'youtube': ['YT_CLIENT_ID', 'YT_CLIENT_SECRET', 'YT_REFRESH_TOKEN'],
}


class ApiError(Exception):
    pass


# ---------- secrets ----------

def load_secrets():
    env = {}
    if SECRETS.exists():
        for line in SECRETS.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    for k in sum(NEEDED.values(), []) + ['IG_API_VERSION', 'IG_HOST']:
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def save_secret(key, value):
    SECRETS.parent.mkdir(parents=True, exist_ok=True)
    lines = SECRETS.read_text(encoding='utf-8-sig').splitlines() if SECRETS.exists() else []
    out, done = [], False
    for line in lines:
        if line.split('=', 1)[0].strip() == key:
            out.append(f'{key}={value}')
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f'{key}={value}')
    SECRETS.write_text('\n'.join(out) + '\n', encoding='utf-8')


def missing(env, channel):
    return [k for k in NEEDED[channel] if not env.get(k)]


# ---------- http ----------

def http(method, url, data=None, headers=None, raw=None, timeout=120):
    headers = dict(headers or {})
    body = raw
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers.setdefault('Content-Type', 'application/x-www-form-urlencoded')
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode('utf-8', 'replace')
            return (json.loads(text) if text.strip().startswith(('{', '[')) else {}), dict(r.headers)
    except urllib.error.HTTPError as e:
        text = e.read().decode('utf-8', 'replace')
        try:
            j = json.loads(text)
            err = j.get('error', {}) if isinstance(j, dict) else {}
            if isinstance(err, dict) and err:
                msg = f"{err.get('message')} [code {err.get('code')} sub {err.get('error_subcode')} type {err.get('type')} trace {err.get('fbtrace_id')}] {err.get('error_user_msg') or ''}"
            elif err:  # Google OAuth: {"error": "invalid_grant", "error_description": "..."}
                msg = f"{err} {j.get('error_description', '')}".strip()
            else:  # upload endpoints answer in other shapes
                msg = re.sub(r'(access_token|token)=[^&\s"]+', r'\1=***', text[:300])
        except ValueError:
            msg = text[:200]
        raise ApiError(f'HTTP {e.code}: {msg}') from None
    except urllib.error.URLError as e:
        raise ApiError(f'연결 실패: {e.reason}') from None


class Graph:
    """Instagram (graph.instagram.com) and Threads (graph.threads.net) share this shape."""

    def __init__(self, host, ver, token):
        self.base, self.token = f'https://{host}/{ver}', token

    def get(self, path, **params):
        params['access_token'] = self.token
        return http('GET', f'{self.base}/{path}?{urllib.parse.urlencode(params)}')[0]

    def post(self, path, **data):
        data['access_token'] = self.token
        return http('POST', f'{self.base}/{path}', data=data)[0]


def ig(env):
    return Graph(env.get('IG_HOST', 'graph.instagram.com'), env.get('IG_API_VERSION', IG_VER), env['IG_ACCESS_TOKEN'])


def th(env):
    return Graph('graph.threads.net', 'v1.0', env['THREADS_ACCESS_TOKEN'])


def wait_ready(g, cid, what, tries=40, gap=5):
    for _ in range(tries):
        st = g.get(cid, fields='status_code').get('status_code', '')
        if st in ('FINISHED', 'PUBLISHED'):
            return
        if st in ('ERROR', 'EXPIRED'):
            raise ApiError(f'{what} 처리 실패({st})')
        time.sleep(gap)
    raise ApiError(f'{what} 처리 시간이 너무 길다')


# ---------- text helpers ----------

def plain(s):
    return re.sub(r'<[^>]+>', '', str(s or '').replace('<br>', ' ')).strip()


def tags(s):
    return re.findall(r'#[^\s#]+', s or '')


def cover_for(date):
    return 'cover_A' if date.day % 2 else 'cover_B'


# ---------- kit ----------

def cmd_kit(spec_path, kit_dir, reel=None, short=None):
    spec = json.loads(pathlib.Path(spec_path).read_text(encoding='utf-8'))
    kit_dir = pathlib.Path(kit_dir)
    today = datetime.date.today()
    cap = spec.get('caption') or {}
    news = spec.get('news') or {}
    comment = f'구독하고 이번 주 표현 PDF 받기 👉 {SUBSCRIBE}'
    if spec.get('source_kind', 'us_news') == 'us_news' and news.get('source_url'):
        comment = f'원문: {news["source_url"]}\n' + comment
    images = sorted(p.name for p in kit_dir.glob('*.jpg'))
    kit = {
        'day': spec.get('day', ''), 'date': today.isoformat(), 'cover': cover_for(today),
        'source_kind': spec.get('source_kind', 'us_news'),
        'hook': plain((spec.get('carousel') or [{}])[0].get('title', '')),
        'instagram': {'images': images, 'caption': cap.get('instagram', ''), 'first_comment': comment},
        'threads': {'text': cap.get('threads', '')},
    }
    if reel:
        kit['reel'] = {'video': str(reel), 'caption': cap.get('instagram', '') + '\n\n' + AI_VOICE}
    if short:
        scenes = (spec.get('short') or {}).get('scenes') or [{}]
        title = plain(scenes[0].get('title', '')) or kit['hook']
        yt_tags = tags(cap.get('youtube', '')) or ['#shorts']
        body = re.sub(r'(\s*#[^\s#]+)+\s*$', '', cap.get('instagram', '')).rstrip()
        kit['youtube'] = {
            'video': str(short), 'title': (title + ' #shorts')[:100],
            'description': f'{body}\n\n{AI_VOICE}\n{" ".join(yt_tags)}',
            'tags': [t.lstrip('#') for t in yt_tags if t != '#shorts'], 'privacy': 'public',
        }
    out = kit_dir / 'kit.json'
    out.write_text(json.dumps(kit, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'OK {out} · 카드 {len(images)}장 · 표지 {kit["cover"]}' + (' · 릴스' if reel else '') + (' · 쇼츠' if short else ''))
    if 'youtube' in kit:
        print(f'쇼츠 제목 확인: {kit["youtube"]["title"]}')
    return 0


# ---------- check ----------

def check_kit(kit, base, channels, env):
    errs = []
    if 'instagram' in channels:
        k = kit['instagram']
        if not 1 <= len(k['images']) <= 10:
            errs.append(f'instagram: 카드 {len(k["images"])}장 (1~10장이어야 한다, 1장은 일요일 한 장 게시물)')
        if k.get('image_urls') and len(k['image_urls']) != len(k['images']):
            errs.append('instagram: 공개 주소 수가 카드 수와 다르다')
        for name in ([] if k.get('image_urls') else k['images']):
            p = base / name
            if not p.exists():
                errs.append(f'instagram: {name} 없음')
            elif p.suffix.lower() not in ('.jpg', '.jpeg'):
                errs.append(f'instagram: {name}은 JPEG가 아니다')
        if len(k['caption']) > 2200:
            errs.append(f'instagram: 캡션 {len(k["caption"])}자 (2200자 이하)')
        if len(tags(k['caption'])) > 5:
            errs.append(f'instagram: 해시태그 {len(tags(k["caption"]))}개 (5개 이하)')
        if not k['caption'].strip():
            errs.append('instagram: 캡션 비어 있음')
    if 'reel' in channels:
        k = kit['reel']
        if not (base / k['video']).exists() and not pathlib.Path(k['video']).exists():
            errs.append(f'reel: {k["video"]} 없음')
        if len(tags(k['caption'])) > 5:
            errs.append('reel: 해시태그 5개 초과')
    if 'threads' in channels:
        t = kit['threads']['text']
        if not t.strip() or len(t) > 500:
            errs.append(f'threads: 글 {len(t)}자 (1~500자)')
        if len(tags(t)) > 1:
            errs.append('threads: 태그 1개 초과')
        if '\n' in t.strip():
            errs.append('threads: 줄바꿈 없이 쓴다')
    if 'youtube' in channels:
        k = kit['youtube']
        if not (base / k['video']).exists() and not pathlib.Path(k['video']).exists():
            errs.append(f'youtube: {k["video"]} 없음')
        if not 1 <= len(k['title']) <= 100 or '<' in k['title'] or '>' in k['title']:
            errs.append('youtube: 제목은 1~100자, < > 없이')
        if not 3 <= len(tags(k['description'].splitlines()[-1] if k['description'] else '')) <= 4:
            errs.append('youtube: 설명란 마지막 줄 해시태그 3~4개')
        if AI_VOICE not in k['description']:
            errs.append('youtube: AI 음성 표기 없음')
    for ch in channels:
        m = missing(env, ch)
        if m:
            errs.append(f'{ch}: 설정 없음 {", ".join(m)} (references/publish_setup.md)')
    return errs


def load_kit(path):
    path = pathlib.Path(path)
    kit = json.loads(path.read_text(encoding='utf-8'))
    return kit, path.parent


def channels_of(kit, only=None):
    chs = [c for c in ('instagram', 'reel', 'threads', 'youtube') if c in kit]
    return [c for c in chs if not only or c in only]


def cmd_check(kit_path):
    kit, base = load_kit(kit_path)
    chs = channels_of(kit)
    errs = check_kit(kit, base, chs, load_secrets())
    for e in errs:
        print('ERROR', e)
    print('OK 검사 통과: ' + ', '.join(chs) if not errs else f'ERROR {len(errs)}건')
    return 1 if errs else 0


# ---------- posting ----------

def host_images(env, kit, base):
    """Copy cards into the public media repo, push, and return public URLs."""
    repo = pathlib.Path(env['MEDIA_REPO_DIR'])
    sub = f'{kit["date"]}-{re.sub(r"[^A-Za-z0-9]+", "", kit.get("day", "")) or "day"}-{secrets.token_hex(3)}'
    (repo / sub).mkdir(parents=True, exist_ok=True)
    for name in kit['instagram']['images']:
        shutil.copyfile(base / name, repo / sub / name)
    for args in (['add', sub], ['commit', '-q', '-m', f'media {sub}'], ['pull', '-q', '--rebase'], ['push', '-q']):
        r = subprocess.run(['git', '-C', str(repo)] + args, capture_output=True, text=True)
        if r.returncode:
            raise ApiError(f'git {args[0]} 실패: {(r.stderr or r.stdout).strip()[:200]}')
    urls = [f'{env["MEDIA_BASE_URL"].rstrip("/")}/{sub}/{n}' for n in kit['instagram']['images']]
    for _ in range(30):
        try:
            _, h = http('HEAD', urls[-1], timeout=20)
            if 'image' in h.get('Content-Type', h.get('content-type', '')):
                return urls
        except ApiError:
            pass
        time.sleep(10)
    raise ApiError(f'공개 주소가 5분 안에 열리지 않는다: {urls[-1]}')


def ig_recent(g, uid, caption, hours=24):
    """같은 캡션으로 최근에 올라간 인스타 게시물 id. 없으면 None."""
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    for m in g.get(f'{uid}/media', fields='id,caption,timestamp', limit=10).get('data', []):
        at = datetime.datetime.strptime(m['timestamp'], '%Y-%m-%dT%H:%M:%S%z')
        if at >= since and (m.get('caption') or '').strip() == caption.strip():
            return m['id']
    return None


def ig_publish(g, uid, cid, caption):
    """게시한다. 인스타가 오류(예: 403 code 4 sub 2207051)를 내고도 올리는 일이 있어, 중복을 막으려고 앞뒤로 확인한다."""
    old = ig_recent(g, uid, caption)  # 조회가 안 되면 여기서 멈춘다(모르는 채로 올리지 않는다)
    if old:
        return old
    try:
        return g.post(f'{uid}/media_publish', creation_id=cid)['id']
    except ApiError:
        time.sleep(10)
        got = ig_recent(g, uid, caption)
        if got:
            return got
        raise


def post_instagram(env, kit, base, mark):
    g, uid = ig(env), env['IG_USER_ID']
    urls = kit['instagram'].get('image_urls') or host_images(env, kit, base)
    if len(urls) == 1:  # 일요일 한 장 게시물 (단일 이미지)
        box = g.post(f'{uid}/media', image_url=urls[0], caption=kit['instagram']['caption'])['id']
        wait_ready(g, box, '한 장 이미지', tries=24)
    else:
        kids = [g.post(f'{uid}/media', image_url=u, is_carousel_item='true')['id'] for u in urls]
        for c in kids:
            wait_ready(g, c, '카드 이미지', tries=24)
        box = g.post(f'{uid}/media', media_type='CAROUSEL', children=','.join(kids), caption=kit['instagram']['caption'])['id']
        wait_ready(g, box, '캐러셀')
    mid = ig_publish(g, uid, box, kit['instagram']['caption'])
    mark(mid)
    note = ''
    try:
        link = g.get(mid, fields='permalink').get('permalink', '')
    except ApiError:
        link, note = '', ' (링크 조회 실패: 게시는 됨)'
    if kit['instagram'].get('first_comment'):
        try:
            g.post(f'{mid}/comments', message=kit['instagram']['first_comment'])
        except ApiError as e:
            note += f' (첫 댓글 실패: {e} → 직접 달기)'
    return mid, link, note


def post_reel(env, kit, base, mark):
    g, uid = ig(env), env['IG_USER_ID']
    video = base / kit['reel']['video'] if (base / kit['reel']['video']).exists() else pathlib.Path(kit['reel']['video'])
    res = g.post(f'{uid}/media', media_type='REELS', upload_type='resumable',
                 caption=kit['reel']['caption'], share_to_feed='true')
    cid = res['id']
    uri = res.get('uri') or f'https://rupload.facebook.com/ig-api-upload/{env.get("IG_API_VERSION", IG_VER)}/{cid}'
    data = video.read_bytes()
    http('POST', uri, raw=data, timeout=600, headers={
        'Authorization': f'OAuth {env["IG_ACCESS_TOKEN"]}', 'offset': '0', 'file_size': str(len(data))})
    wait_ready(g, cid, '릴스 영상', tries=60, gap=10)
    mid = ig_publish(g, uid, cid, kit['reel']['caption'])
    mark(mid)
    return mid, permalink(g, mid), ''


def post_threads(env, kit, base, mark):
    g, uid = th(env), env['THREADS_USER_ID']
    cid = g.post(f'{uid}/threads', media_type='TEXT', text=kit['threads']['text'])['id']
    for _ in range(12):
        st = g.get(cid, fields='status').get('status', 'FINISHED')
        if st == 'FINISHED':
            break
        if st in ('ERROR', 'EXPIRED'):
            raise ApiError(f'스레드 글 처리 실패({st})')
        time.sleep(5)
    mid = g.post(f'{uid}/threads_publish', creation_id=cid)['id']
    mark(mid)
    return mid, permalink(g, mid), ''


def permalink(g, mid):
    try:
        return g.get(mid, fields='permalink').get('permalink', '')
    except ApiError:
        return ''


def yt_token(env):
    try:
        res, _ = http('POST', 'https://oauth2.googleapis.com/token', data={
            'client_id': env['YT_CLIENT_ID'], 'client_secret': env['YT_CLIENT_SECRET'],
            'refresh_token': env['YT_REFRESH_TOKEN'], 'grant_type': 'refresh_token'})
    except ApiError as e:
        raise ApiError(f'유튜브 권한 끊김({e}) → 운영자가 `publish.py auth-youtube` 실행') from None
    return res['access_token']


def post_youtube(env, kit, base, mark):
    try:
        return _post_youtube(env, kit, base, mark)
    except ApiError as e:
        if 'HTTP 401' not in str(e):
            raise
        print(f'유튜브 401 → 새 토큰으로 한 번 더 ({e})')
        return _post_youtube(env, kit, base, mark)


def _post_youtube(env, kit, base, mark):
    k = kit['youtube']
    video = base / k['video'] if (base / k['video']).exists() else pathlib.Path(k['video'])
    data = video.read_bytes()
    token = yt_token(env)
    status = {'privacyStatus': k.get('privacy', 'public'), 'selfDeclaredMadeForKids': False}
    if k.get('publish_at'):  # 유튜브 공식 예약: 비공개로 올리고 그 시각에 유튜브가 공개한다
        status['privacyStatus'] = 'private'
        status['publishAt'] = to_utc_iso(k['publish_at'])
    meta = {'snippet': {'title': k['title'], 'description': k['description'], 'tags': k.get('tags', []),
                        'categoryId': '27', 'defaultLanguage': 'ko'},
            'status': status}
    _, h = http('POST', 'https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status',
                raw=json.dumps(meta).encode(), headers={
                    'Authorization': f'Bearer {token}', 'Content-Type': 'application/json; charset=UTF-8',
                    'X-Upload-Content-Type': 'video/mp4', 'X-Upload-Content-Length': str(len(data))})
    loc = h.get('Location') or h.get('location')
    if not loc:
        raise ApiError('업로드 주소를 받지 못했다')
    res, _ = http('PUT', loc, raw=data, timeout=900, headers={'Authorization': f'Bearer {token}', 'Content-Type': 'video/mp4'})
    vid = res['id']
    mark(vid)
    note = ''
    got = (res.get('status') or {}).get('privacyStatus', '')
    if k.get('publish_at'):
        note = f' (예약: {k["publish_at"]} 공개)' if got == 'private' else f' (공개 상태 {got}: 예약 확인 필요)'
    elif got and got != k.get('privacy', 'public'):
        note = f' (공개 상태 {got}: API 프로젝트 감사 전이라 비공개로 잠김 → 유튜브 스튜디오에서 공개로 바꾸기)'
    return vid, f'https://youtube.com/shorts/{vid}', note


POSTERS = {'instagram': post_instagram, 'reel': post_reel, 'threads': post_threads, 'youtube': post_youtube}
FORMAT = {'instagram': 'carousel', 'reel': 'reel', 'threads': 'threads', 'youtube': 'shorts'}
PLATFORM_ACCOUNT = 'jungsalesnote'


def log_post(kit, channel, url):
    if os.environ.get('JUNGSALES_NO_LOG'):  # GitHub Actions: 기록은 PC의 queue-status가 가져와 남긴다
        return
    now = datetime.datetime.now()
    with open(ROOT / 'data' / 'post_log.csv', 'a', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        if f.tell() == 0:
            w.writerow(['posted_at', 'day', 'channel', 'url', 'cover', 'source_kind'])
        w.writerow([now.strftime('%Y-%m-%d %H:%M'), kit.get('day', ''), channel, url, kit.get('cover', ''), kit.get('source_kind', '')])
    slides = len(kit['instagram']['images']) if channel == 'instagram' else ''
    with open(ROOT / 'data' / 'benchmark_db.csv', 'a', newline='', encoding='utf-8') as f:
        csv.writer(f).writerow([now.strftime('%Y-%m-%d'), 'own', url, PLATFORM_ACCOUNT, '', '', FORMAT[channel], slides,
                                kit.get('hook', ''), '', '', '', '', '', '',
                                f'{kit.get("cover", "")};{kit.get("source_kind", "")};posted={now:%H:%M}'])


def cmd_post(kit_path, only=None):
    kit, base = load_kit(kit_path)
    env = load_secrets()
    chs = channels_of(kit, only)
    errs = check_kit(kit, base, chs, env)
    if errs:
        for e in errs:
            print('ERROR', e)
        print('게시하지 않았다.')
        return 1
    res_path = base / 'kit_result.json'
    done = json.loads(res_path.read_text(encoding='utf-8')) if res_path.exists() else {}
    fails = 0
    for ch in chs:
        if done.get(ch, {}).get('id'):
            print(f'SKIP {ch}: 이미 게시됨 {done[ch].get("url", "")}')
            continue
        def mark(mid, ch=ch):
            done[ch] = {'id': mid, 'url': '', 'at': datetime.datetime.now().isoformat(timespec='minutes')}
            res_path.write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding='utf-8')

        try:
            mid, url, note = POSTERS[ch](env, kit, base, mark)
        except (ApiError, KeyError, OSError) as e:
            fails += 1
            posted = done.get(ch, {}).get('id')
            print(f'FAIL {ch}: {e}' + (' (게시는 됐다. 다시 올리지 않는다)' if posted else ''))
            if posted:
                log_post(kit, ch, '')
            continue
        done[ch]['url'] = url
        res_path.write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding='utf-8')
        log_post(kit, ch, url)
        print(f'OK {ch}: {url or "(링크는 앱에서 확인)"}{note}')
    return 1 if fails else 0


# ---------- schedule queue (GitHub Actions posts at the set time, PC can be off) ----------

KST = datetime.timezone(datetime.timedelta(hours=9))
STALE_HOURS = 6  # 예약 시각보다 이만큼 넘게 늦으면 올리지 않고 알린다
SYNCED = SECRETS.parent / 'queue_synced.json'


def to_utc_iso(s):
    t = datetime.datetime.fromisoformat(s)
    if t.tzinfo is None:
        t = t.replace(tzinfo=KST)
    return t.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def git(repo, *args):
    r = subprocess.run(['git', '-C', str(repo)] + list(args), capture_output=True, text=True)
    if r.returncode:
        raise ApiError(f'git {args[0]} 실패: {(r.stderr or r.stdout).strip()[:200]}')
    return r.stdout


def load_json(p, default):
    p = pathlib.Path(p)
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else default


def cmd_queue(kit_path, at):
    """PC에서: 카드를 공개 저장소에 미리 올리고, 유튜브는 공식 예약으로 업로드, 나머지는 대기열에 넣는다."""
    t = datetime.datetime.fromisoformat(at)
    t = t.replace(tzinfo=KST) if t.tzinfo is None else t
    if t <= datetime.datetime.now(KST) + datetime.timedelta(minutes=20):
        print('ERROR 예약 시각은 지금부터 20분 뒤 이후로 잡는다')
        return 1
    kit, base = load_kit(kit_path)
    env = load_secrets()
    done = load_json(base / 'kit_result.json', {})
    chs = [c for c in channels_of(kit) if not done.get(c, {}).get('id')]
    errs = check_kit(kit, base, chs, env)
    if errs:
        for e in errs:
            print('ERROR', e)
        print('예약하지 않았다.')
        return 1
    repo = pathlib.Path(env['MEDIA_REPO_DIR'])
    git(repo, 'pull', '-q', '--rebase')
    slug = f'{kit["date"]}-{re.sub(r"[^A-Za-z0-9]+", "", kit.get("day", "")) or "day"}-{secrets.token_hex(3)}'
    dest = repo / 'queue' / slug
    dest.mkdir(parents=True, exist_ok=True)
    q = json.loads(json.dumps(kit))
    q['publish_at'] = t.isoformat()
    if 'instagram' in chs:
        q['instagram']['image_urls'] = host_images(env, kit, base)
        print(f'OK 카드 {len(q["instagram"]["image_urls"])}장 공개 주소 준비')
    if 'reel' in chs:
        src = base / kit['reel']['video'] if (base / kit['reel']['video']).exists() else pathlib.Path(kit['reel']['video'])
        shutil.copyfile(src, dest / 'reel.mp4')
        q['reel']['video'] = 'reel.mp4'
    result = {c: v for c, v in done.items()}
    if 'youtube' in chs:
        kit['youtube']['publish_at'] = t.isoformat()

        def mark(mid):
            done['youtube'] = {'id': mid, 'url': '', 'at': datetime.datetime.now().isoformat(timespec='minutes')}
            (base / 'kit_result.json').write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding='utf-8')
        vid, url, note = post_youtube(env, kit, base, mark)
        done['youtube']['url'] = url
        (base / 'kit_result.json').write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding='utf-8')
        log_post(kit, 'youtube', url)
        result['youtube'] = done['youtube']
        q['youtube'] = {k: v for k, v in kit['youtube'].items() if k != 'video'}
        print(f'OK youtube: {url}{note}')
    (dest / 'kit.json').write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding='utf-8')
    (dest / 'kit_result.json').write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding='utf-8')
    (repo / 'tools').mkdir(exist_ok=True)
    shutil.copyfile(pathlib.Path(__file__).resolve(), repo / 'tools' / 'publish.py')  # Actions가 쓰는 사본을 최신으로
    git(repo, 'add', str(dest.relative_to(repo)), 'tools')
    git(repo, 'commit', '-q', '-m', f'queue {slug}')
    git(repo, 'pull', '-q', '--rebase')
    git(repo, 'push', '-q')
    links = load_json(SYNCED, {})
    links.setdefault('_kits', {})[slug] = str(base.resolve())
    for c in result:
        links[f'{slug}:{c}'] = 1
    SYNCED.parent.mkdir(parents=True, exist_ok=True)
    SYNCED.write_text(json.dumps(links, ensure_ascii=False, indent=1), encoding='utf-8')
    rest = [c for c in chs if c != 'youtube']
    print(f'OK 예약 {t:%Y-%m-%d %H:%M} KST · GitHub Actions가 올릴 채널: {", ".join(rest) or "없음"} · queue/{slug}')
    return 0


def cmd_run_queue():
    """GitHub Actions에서: 시각이 된 예약을 올리고 결과를 저장소에 남긴다."""
    env = load_secrets()
    repo = pathlib.Path(env.get('MEDIA_REPO_DIR') or '.')
    now = datetime.datetime.now(datetime.timezone.utc)
    rc = 0
    for kp in sorted((repo / 'queue').glob('*/kit.json')):
        kit = json.loads(kp.read_text(encoding='utf-8'))
        at = datetime.datetime.fromisoformat(kit['publish_at'])
        done = load_json(kp.parent / 'kit_result.json', {})
        rest = [c for c in channels_of(kit) if not done.get(c, {}).get('id')]
        if not rest or at > now:
            continue
        slug = kp.parent.name
        if (now - at).total_seconds() > STALE_HOURS * 3600:
            if not done.get('_stale'):
                print(f'STALE {slug}: 예약 시각에서 {STALE_HOURS}시간 넘게 지나 올리지 않음 ({", ".join(rest)})')
                done['_stale'] = now.isoformat(timespec='minutes')
                (kp.parent / 'kit_result.json').write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding='utf-8')
                rc = 1
            continue
        print(f'== {slug} ({kit.get("day", "")}, 예약 {at.astimezone(KST):%m-%d %H:%M} KST): {", ".join(rest)}')
        try:
            rc |= cmd_post(str(kp), rest)
        finally:
            save_queue(repo, f'posted {slug}')
    save_queue(repo, 'queue: stale')
    return rc


def save_queue(repo, msg):
    git(repo, 'add', 'queue')
    if subprocess.run(['git', '-C', str(repo), 'diff', '--cached', '--quiet']).returncode:
        git(repo, 'commit', '-q', '-m', msg)
        git(repo, 'pull', '-q', '--rebase')
        git(repo, 'push', '-q')


def cmd_queue_status():
    """PC에서: 예약 결과를 가져와 기록(post_log·benchmark_db)에 남기고, 남은 예약을 보여 준다."""
    env = load_secrets()
    repo = pathlib.Path(env['MEDIA_REPO_DIR'])
    git(repo, 'pull', '-q', '--rebase')
    links = load_json(SYNCED, {})
    now = datetime.datetime.now(datetime.timezone.utc)
    shown = 0
    for kp in sorted((repo / 'queue').glob('*/kit.json')):
        kit = json.loads(kp.read_text(encoding='utf-8'))
        at = datetime.datetime.fromisoformat(kit['publish_at'])
        done = load_json(kp.parent / 'kit_result.json', {})
        slug = kp.parent.name
        local = links.get('_kits', {}).get(slug)
        for c in channels_of(kit):
            r = done.get(c, {})
            if r.get('id') and not links.get(f'{slug}:{c}'):
                log_post(kit, c, r.get('url', ''))
                links[f'{slug}:{c}'] = 1
                if local and pathlib.Path(local).exists():
                    lr = load_json(pathlib.Path(local) / 'kit_result.json', {})
                    lr[c] = r
                    (pathlib.Path(local) / 'kit_result.json').write_text(json.dumps(lr, ensure_ascii=False, indent=1), encoding='utf-8')
        if (now - at).days > 7:
            continue
        shown += 1
        print(f'{at.astimezone(KST):%Y-%m-%d %H:%M} KST {kit.get("day", "")} {slug}')
        for c in channels_of(kit):
            r = done.get(c, {})
            state = f'OK {r.get("url") or "(링크는 앱에서 확인)"}' if r.get('id') else ('지남(안 올림)' if done.get('_stale') else '대기')
            print(f'  {c}: {state}')
    SYNCED.write_text(json.dumps(links, ensure_ascii=False, indent=1), encoding='utf-8')
    if not shown:
        print('최근 7일 예약 없음')
    return 0


CLOUD_SECRETS = ['IG_USER_ID', 'IG_ACCESS_TOKEN', 'THREADS_USER_ID', 'THREADS_ACCESS_TOKEN',
                 'YT_CLIENT_ID', 'YT_CLIENT_SECRET', 'YT_REFRESH_TOKEN']


def gh_repo_slug(env):
    if os.environ.get('GITHUB_REPOSITORY'):
        return os.environ['GITHUB_REPOSITORY']
    url = git(pathlib.Path(env['MEDIA_REPO_DIR']), 'remote', 'get-url', 'origin').strip()
    m = re.search(r'github\.com[/:]([^/]+/[^/.]+)', url)
    if not m:
        raise ApiError('미디어 저장소가 GitHub 저장소가 아니다')
    return m.group(1)


def gh_set_secrets(slug, pat, values):
    """Encrypt with the repo's public key (libsodium sealed box) and store as Actions secrets. Never prints values."""
    try:
        from nacl import encoding, public
    except ImportError:
        raise ApiError('PyNaCl 없음 → `python -m pip install pynacl` 후 다시 실행') from None
    h = {'Authorization': f'Bearer {pat}', 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'}
    key, _ = http('GET', f'https://api.github.com/repos/{slug}/actions/secrets/public-key', headers=h)
    box = public.SealedBox(public.PublicKey(key['key'].encode(), encoding.Base64Encoder()))
    for name, val in values.items():
        enc = encoding.Base64Encoder().encode(box.encrypt(val.encode())).decode()
        http('PUT', f'https://api.github.com/repos/{slug}/actions/secrets/{name}',
             raw=json.dumps({'encrypted_value': enc, 'key_id': key['key_id']}).encode(),
             headers={**h, 'Content-Type': 'application/json'})
        print(f'OK GitHub 비밀값 {name}')


def cmd_sync_github_secrets():
    """운영자가 직접 실행: 클립보드의 GitHub 토큰(PAT)으로 secrets.env 값을 GitHub Actions 비밀값에 넣는다."""
    raw = subprocess.run(['powershell', '-NoProfile', '-Command', 'Get-Clipboard'],
                         capture_output=True, text=True, encoding='utf-8').stdout
    pat = ''.join(raw.split())
    if not pat.startswith(('github_pat_', 'ghp_')):
        print('클립보드에 GitHub 토큰(github_pat_…)이 없다. 토큰을 복사한 뒤 다시 실행한다.')
        return 1
    env = load_secrets()
    miss = [k for k in CLOUD_SECRETS if not env.get(k)]
    if miss:
        print('ERROR secrets.env에 없음: ' + ', '.join(miss))
        return 1
    slug = gh_repo_slug(env)
    gh_set_secrets(slug, pat, {**{k: env[k] for k in CLOUD_SECRETS}, 'GH_PAT': pat})
    subprocess.run(['powershell', '-NoProfile', '-Command', 'Set-Clipboard -Value " "'])
    print(f'OK {slug} 비밀값 {len(CLOUD_SECRETS) + 1}개 저장 (클립보드 비움)')
    return 0


def cmd_refresh_cloud():
    """(GitHub Actions 전용, 매주) 스레드 토큰을 연장해 GitHub 비밀값을 바꾼다."""
    env = load_secrets()
    rc = 0
    if env.get('THREADS_ACCESS_TOKEN') and os.environ.get('GH_PAT'):
        try:
            r, _ = http('GET', 'https://graph.threads.net/refresh_access_token?' + urllib.parse.urlencode(
                {'grant_type': 'th_refresh_token', 'access_token': env['THREADS_ACCESS_TOKEN']}))
            gh_set_secrets(gh_repo_slug(env), os.environ['GH_PAT'], {'THREADS_ACCESS_TOKEN': r['access_token']})
            print(f'OK 스레드 토큰 연장 ({int(r.get("expires_in", 0)) // 86400}일)')
        except (ApiError, KeyError) as e:
            print(f'FAIL 스레드 토큰: {e}')
            rc = 1
    # 유튜브는 예약할 때 PC에서 공식 예약으로 올리므로 Actions에서는 쓰지 않는다(PC의 주간 refresh가 점검).
    return rc


# ---------- status / comments / reply ----------

def cmd_status():
    env = load_secrets()
    if not missing(env, 'reel'):
        g = ig(env)
        items = g.get(f'{env["IG_USER_ID"]}/media', fields='caption,media_type,timestamp', limit=100).get('data', [])
        cards = sum(1 for m in items if m.get('media_type') in ('CAROUSEL_ALBUM', 'IMAGE'))
        print(f'다음 Day: Day {cards + 1} (카드 게시물 {cards}개{"+" if len(items) == 100 else ""})')
        print(f'오늘 표지: {cover_for(datetime.date.today())}')
        for m in items[:6]:
            first = (m.get('caption') or '').splitlines()[0][:40] if m.get('caption') else ''
            print(f'IG {m.get("timestamp", "")[:10]} {m.get("media_type", "")[:8]} {first}')
    else:
        print('인스타 설정 없음')
    if not missing(env, 'threads'):
        g = th(env)
        for m in g.get(f'{env["THREADS_USER_ID"]}/threads', fields='text,timestamp', limit=5).get('data', []):
            print(f'TH {m.get("timestamp", "")[:10]} {(m.get("text") or "")[:40]}')
    else:
        print('스레드 설정 없음')
    if all(env.get(k) for k in ('YT_CLIENT_ID', 'YT_CLIENT_SECRET', 'YT_REFRESH_TOKEN')):
        yt_token(env)
        print('YT 연결됨 (업로드 권한)')
    else:
        print('유튜브 설정 없음')
    return 0


def cmd_comments(posts=7):
    env = load_secrets()
    if missing(env, 'reel'):
        print('인스타 설정 없음')
        return 1
    g, uid = ig(env), env['IG_USER_ID']
    me = g.get(uid, fields='username').get('username', '')
    out = []
    for m in g.get(f'{uid}/media', fields='permalink', limit=posts).get('data', []):
        for c in g.get(f'{m["id"]}/comments', fields='id,text,username,replies{username}', limit=50).get('data', []):
            if '표현' not in (c.get('text') or '') or c.get('username') == me:
                continue
            if any(r.get('username') == me for r in (c.get('replies') or {}).get('data', [])):
                continue
            out.append({'comment_id': c['id'], 'post': m.get('permalink', ''), 'user': c.get('username', ''), 'text': c.get('text', '')})
            if len(out) >= 20:
                break
    path = pathlib.Path('comments.json')
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'OK 답글 필요 {len(out)}개 → {path.resolve()}')
    return 0


def cmd_reply(path):
    env = load_secrets()
    g = ig(env)
    items = json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
    ok = 0
    for it in items:
        try:
            g.post(f'{it["comment_id"]}/replies', message=it['text'])
            ok += 1
        except ApiError as e:
            print(f'FAIL {it["comment_id"]}: {e}')
    print(f'OK 답글 {ok}/{len(items)}개')
    return 0 if ok == len(items) else 1


# ---------- tokens ----------

def cmd_refresh():
    env = load_secrets()
    if env.get('IG_ACCESS_TOKEN') and env.get('IG_HOST', 'graph.instagram.com') == 'graph.instagram.com':
        try:
            r, _ = http('GET', 'https://graph.instagram.com/refresh_access_token?' + urllib.parse.urlencode(
                {'grant_type': 'ig_refresh_token', 'access_token': env['IG_ACCESS_TOKEN']}))
            save_secret('IG_ACCESS_TOKEN', r['access_token'])
            print(f'OK 인스타 토큰 연장 ({int(r.get("expires_in", 0)) // 86400}일)')
        except (ApiError, KeyError) as e:
            print(f'FAIL 인스타 토큰: {e}')
    if env.get('THREADS_ACCESS_TOKEN'):
        try:
            r, _ = http('GET', 'https://graph.threads.net/refresh_access_token?' + urllib.parse.urlencode(
                {'grant_type': 'th_refresh_token', 'access_token': env['THREADS_ACCESS_TOKEN']}))
            save_secret('THREADS_ACCESS_TOKEN', r['access_token'])
            print(f'OK 스레드 토큰 연장 ({int(r.get("expires_in", 0)) // 86400}일)')
        except (ApiError, KeyError) as e:
            print(f'FAIL 스레드 토큰: {e}')
    if all(env.get(k) for k in ('YT_CLIENT_ID', 'YT_CLIENT_SECRET', 'YT_REFRESH_TOKEN')):
        try:
            yt_token(env)
            exp = env.get('YT_REFRESH_EXPIRES', '')
            print('OK 유튜브 권한 살아 있음' + (f' (테스트 상태라 {exp}에 끊김)' if exp else ''))
        except ApiError as e:
            print(f'FAIL 유튜브: {e}')
    save_secret('TOKENS_REFRESHED', datetime.date.today().isoformat())
    return 0


def cmd_auth_youtube():
    env = load_secrets()
    if not env.get('YT_CLIENT_ID') or not env.get('YT_CLIENT_SECRET'):
        print('ERROR YT_CLIENT_ID, YT_CLIENT_SECRET를 먼저 secrets.env에 넣는다 (references/publish_setup.md)')
        return 1
    state, box = secrets.token_urlsafe(16), {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get('state', [''])[0] == state:
                box['code'] = q.get('code', [''])[0]
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write('완료. 이 창을 닫아도 됩니다.'.encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(('127.0.0.1', 0), H)
    redirect = f'http://127.0.0.1:{srv.server_port}'
    url = 'https://accounts.google.com/o/oauth2/v2/auth?' + urllib.parse.urlencode({
        'client_id': env['YT_CLIENT_ID'], 'redirect_uri': redirect, 'response_type': 'code',
        'scope': 'https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.force-ssl', 'access_type': 'offline',
        'prompt': 'select_account consent', 'state': state})
    print('브라우저에서 정과장의 해외영업노트 채널 계정으로 동의한다.')
    webbrowser.open(url)
    srv.timeout = 10
    deadline = time.time() + 300
    while 'code' not in box and time.time() < deadline:
        srv.handle_request()
    if not box.get('code'):
        print('ERROR 동의를 받지 못했다')
        return 1
    r, _ = http('POST', 'https://oauth2.googleapis.com/token', data={
        'code': box['code'], 'client_id': env['YT_CLIENT_ID'], 'client_secret': env['YT_CLIENT_SECRET'],
        'redirect_uri': redirect, 'grant_type': 'authorization_code'})
    if not r.get('refresh_token'):
        print('ERROR refresh_token이 오지 않았다. 구글 계정 보안 설정에서 앱 접근을 지우고 다시 한다')
        return 1
    save_secret('YT_REFRESH_TOKEN', r['refresh_token'])
    save_secret('YT_AUTHED', datetime.date.today().isoformat())
    days = int(r.get('refresh_token_expires_in', 0)) // 86400
    if days:  # Google sends this only while the OAuth app is in Testing status
        exp = (datetime.date.today() + datetime.timedelta(days=days)).isoformat()
        save_secret('YT_REFRESH_EXPIRES', exp)
        print(f'WARN 구글 앱이 테스트 상태라 {exp}에 다시 끊긴다 → 구글 클라우드 콘솔 > OAuth 동의 화면(대상) > 앱 게시(프로덕션)')
    else:
        save_secret('YT_REFRESH_EXPIRES', '')
    print('OK 유튜브 업로드·댓글 권한 저장')
    ch, _ = http('GET', 'https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true',
                 headers={'Authorization': f'Bearer {r["access_token"]}'})
    names = [c['snippet']['title'] for c in ch.get('items', [])]
    if not names:
        print('ERROR 고른 계정에 유튜브 채널이 없다 → 다시 실행해 채널 이름이 보이는 계정을 고른다')
        return 1
    print('연결된 채널: ' + ', '.join(names))
    return 0


def cmd_set_token(channel, ig_id=None):
    """Read a token from the clipboard, check it, save it with the account id. Never prints the token."""
    raw = subprocess.run(['powershell', '-NoProfile', '-Command', 'Get-Clipboard'],
                         capture_output=True, text=True, encoding='utf-8').stdout
    tok = ''.join(raw.split())
    if len(tok) < 40:
        print('클립보드에 토큰이 없다. 토큰을 복사한 뒤 다시 실행한다.')
        return 1
    if channel == 'threads':
        me = Graph('graph.threads.net', 'v1.0', tok).get('me', fields='id,username')
        save_secret('THREADS_USER_ID', me['id'])
        save_secret('THREADS_ACCESS_TOKEN', tok)
    elif channel == 'instagram':
        try:  # Instagram-login token
            me = Graph('graph.instagram.com', IG_VER, tok).get('me', fields='user_id,username')
            uid, host = me.get('user_id') or me['id'], 'graph.instagram.com'
        except ApiError:  # unified login: system-user token on graph.facebook.com
            g = Graph('graph.facebook.com', IG_VER, tok)
            if ig_id:  # account id shown in the dashboard's token table
                acct = g.get(ig_id, fields='id,username')
            else:
                pages = g.get('me/accounts', fields='instagram_business_account{id,username}').get('data', [])
                acct = next((p['instagram_business_account'] for p in pages if p.get('instagram_business_account')), None)
            if not acct:
                print('인스타 계정을 못 찾음: set-token instagram <대시보드의 인스타 계정 ID> 로 다시 실행')
                return 1
            me, uid, host = acct, acct['id'], 'graph.facebook.com'
        save_secret('IG_USER_ID', uid)
        save_secret('IG_HOST', host)
        save_secret('IG_ACCESS_TOKEN', tok)
    else:
        print('threads 또는 instagram')
        return 2
    subprocess.run(['powershell', '-NoProfile', '-Command', 'Set-Clipboard -Value " "'])
    print(f'OK {channel} @{me.get("username", "")} 저장 (클립보드 비움)')
    return 0


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]

    def opt(name):
        if name in rest:
            i = rest.index(name)
            v = rest[i + 1]
            del rest[i:i + 2]
            return v
        return None

    try:
        if cmd == 'status':
            return cmd_status()
        if cmd == 'kit':
            reel, short = opt('--reel'), opt('--short')
            return cmd_kit(rest[0], rest[1], reel, short)
        if cmd == 'check':
            return cmd_check(rest[0])
        if cmd == 'post':
            only = opt('--only')
            return cmd_post(rest[0], only.split(',') if only else None)
        if cmd == 'queue':
            at = opt('--at')
            if not at:
                print('usage: publish.py queue <kit.json> --at "YYYY-MM-DD HH:MM"')
                return 2
            return cmd_queue(rest[0], at)
        if cmd == 'run-queue':
            return cmd_run_queue()
        if cmd == 'queue-status':
            return cmd_queue_status()
        if cmd == 'sync-github-secrets':
            return cmd_sync_github_secrets()
        if cmd == 'refresh-cloud':
            return cmd_refresh_cloud()
        if cmd == 'comments':
            n = opt('--posts')
            return cmd_comments(int(n) if n else 7)
        if cmd == 'reply':
            return cmd_reply(rest[0])
        if cmd == 'refresh':
            return cmd_refresh()
        if cmd == 'auth-youtube':
            return cmd_auth_youtube()
        if cmd == 'set-token':
            return cmd_set_token(*rest[:2])
    except ApiError as e:
        print(f'FAIL {e}')
        if 'quota' in str(e).lower() or '429' in str(e):
            print('무료 한도 초과. 돈을 내는 방법으로 풀지 않는다: 내일 같은 명령을 다시 실행한다(이미 올린 채널은 건너뛴다).')
        return 1
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
