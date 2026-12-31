import asyncio
import base64
import html
import io
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import discord
import aiohttp
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()
TRIGGER_CHANNEL_ID = int(os.getenv('TRIGGER_CHANNEL_ID', '0'))
logging.basicConfig(level=logging.INFO)
log = logging.getLogger('Voxly')
escape = html.escape
rooms = {}
cooldowns = {}
lock = asyncio.Lock()
ready = asyncio.Event()
archive_slot = asyncio.Semaphore(1)
ARCHIVE_STORAGE_LIMIT = 2_000_000_000
ARCHIVE_DIR = Path(os.getenv('ARCHIVE_DIR') or Path(os.getenv('DATA_DIR') or Path(__file__).parent / 'data') / 'archives')
ARCHIVE_TOKEN = re.compile(r'[A-Za-z0-9_-]{43}')
archive_disk_lock = threading.Lock()
PUBLIC_BASE_URL = os.getenv('PUBLIC_BASE_URL', '').strip().rstrip('/') or f'http://localhost:{os.getenv("PORT", "8080")}'
ARCHIVE_HEADERS = {
    'Cache-Control': 'private, no-store',
    'Referrer-Policy': 'no-referrer',
    'X-Robots-Tag': 'noindex, nofollow, noarchive',
    'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; img-src https: http: data:; media-src https: http:; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
}


def stamp(dt):
    return dt.astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M')


CSS = '''
*{box-sizing:border-box}body{margin:0;background:#313338;color:#dbdee1;font:16px/1.45 sans-serif;overflow-wrap:anywhere}
header{background:#2b2d31;border-bottom:1px solid #191a1d;padding:28px max(16px,calc(50% - 470px));color:#b5bac1}
strong{color:#aab3ff;letter-spacing:1px}h1{color:white;margin:8px 0;font-size:26px}
main{max-width:980px;margin:24px auto}article{position:relative;padding:0 16px 0 72px;margin-top:20px}
.avatar{width:40px;height:40px;border-radius:50%;vertical-align:middle;background:#5865f2}article .avatar{position:absolute;left:16px}
time,small{color:#b5bac1;font-size:12px}section{position:relative;padding:2px 0}section:hover{background:#2e3035}
.mini{position:absolute;left:-49px;visibility:hidden}section:hover .mini{visibility:visible}
a{color:#57caff;text-decoration:none}a:hover{text-decoration:underline}mark,span{color:#dee0ff;background:#43466b;border-radius:5px;padding:1px 5px}
aside{border-left:2px solid #80848e;padding-left:10px;color:#b5bac1;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.media{display:block;max-width:min(400px,100%);border-radius:8px;margin:6px 0}.file,span{display:inline-block;padding:6px 10px;background:#2b2d31;border:1px solid #41434a;margin:4px 4px 0 0;border-radius:8px}
.emoji{width:1.4em;height:1.4em;object-fit:contain;vertical-align:-.3em}.sticker{display:block;max-width:min(160px,100%);max-height:160px;object-fit:contain;margin:6px 0}.invite{display:block;max-width:350px;padding:12px;background:#2b2d31;border:1px solid #41434a;border-radius:8px;margin:6px 0;color:#dbdee1}.invite b{display:block;margin:5px 0}.invite strong{display:block;background:#248046;color:white;text-align:center;padding:6px;border-radius:4px;margin-top:8px;letter-spacing:normal}.reactions{display:block}.reaction{background:#2b2d31}body{font-family:Arial,"Segoe UI Emoji","Apple Color Emoji","Noto Color Emoji",sans-serif}
.voxly-warning{max-width:980px;margin:16px auto 0;padding:14px 18px;background:#3f2c14;border:1px solid #d99b32;border-radius:8px;color:#ffd88a}.voxly-save{display:inline-block;margin-top:10px;padding:10px 16px;background:#5865f2;color:white!important;border-radius:5px;font-weight:bold}.voxly-save:hover{background:#4752c4;text-decoration:none}
'''


def avatar(user):
    url = escape(str(user.display_avatar.url))
    return f'''<img class="avatar" alt="" src="{url}" onerror="this.onerror=null;this.src='data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 40 40%22%3E%3Ccircle cx=%2220%22 cy=%2214%22 r=%228%22 fill=%22white%22/%3E%3Ccircle cx=%2220%22 cy=%2240%22 r=%2216%22 fill=%22white%22/%3E%3C/svg%3E'">'''


def media(url, video=False, *, embedded=None, link=None, label='Изображение'):
    if not url or not re.match(r'https?://', str(url), re.I):
        return ''
    src = escape(embedded or str(url))
    if video:
        return f'<video class="media" controls preload="none" src="{src}"></video>'
    return f'<a href="{escape(link or str(url))}" rel="noreferrer"><img class="media" loading="lazy" alt="{escape(label)}" src="{src}"></a>'


TOKEN = re.compile(r'<@!?\d{1,20}>|<@&\d{1,20}>|<#\d{1,20}>|<a?:[\w~]+:\d{1,20}>|https?://[^\s<>]+|(?<!\w)@(?:everyone|here)\b', re.I)
INVITE = re.compile(r'https?://(?:discord\.gg/|(?:www\.)?discord(?:app)?\.com/invite/)([a-z0-9-]+)/?(?:[?#][^\s<>]*)?$', re.I)
IMAGE_EXTENSIONS = {'.gif', '.png', '.jpg', '.jpeg', '.webp', '.avif'}
VIDEO_EXTENSIONS = {'.mp4', '.webm', '.mov'}
ATTACHMENT_HOSTS = {'cdn.discordapp.com', 'media.discordapp.net'}
IMAGE_MIMES = {'image/gif', 'image/png', 'image/apng', 'image/jpeg', 'image/webp', 'image/avif'}


def attachment_key(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    match = re.match(r'^/attachments/(\d+)/(\d+)/[^/]+$', parsed.path)
    if parsed.scheme == 'https' and parsed.netloc.lower() in ATTACHMENT_HOSTS and match:
        return match.groups()


def media_extension(url):
    filename = url.split('?', 1)[0].split('#', 1)[0].rsplit('/', 1)[-1]
    return '.' + filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''


@dataclass
class AttachmentBudget:
    remaining: int = 5 * 1024 * 1024
    requests: int = 24


async def inline_attachment(attachment, budget):
    url = attachment.url
    if not attachment_key(url) or not budget.requests:
        return None
    limit = max(0, (budget.remaining - 64) // 4 * 3)
    if not 0 < attachment.size <= limit:
        return None
    budget.requests -= 1
    try:
        timeout = aiohttp.ClientTimeout(total=4)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, allow_redirects=False) as response:
                mime = response.content_type.lower()
                if response.status != 200 or mime not in IMAGE_MIMES:
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(data) + len(chunk) > limit:
                        return None
                    data.extend(chunk)
                if data:
                    source = f'data:{mime};base64,' + base64.b64encode(data).decode('ascii')
                    budget.remaining -= len(source)
                    return source
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        return None


def emoji_image(emoji):
    if isinstance(emoji, str):
        return escape(emoji)
    name = escape(emoji.name or 'emoji')
    url = escape(str(emoji.url))
    if not url:
        return name
    return f'<img class="emoji" alt=":{name}:" title=":{name}:" src="{url}">'


async def sticker_source(sticker, cache):
    if sticker.id in cache:
        return cache[sticker.id]
    source = str(sticker.url)
    if sticker.format != discord.StickerFormatType.lottie and len(cache) < 32:
        try:
            data = await asyncio.wait_for(sticker.read(), timeout=5)
            if len(data) <= 512 * 1024 and sum(len(s) for s in cache.values()) < 2 * 1024 * 1024:
                mime = 'image/gif' if sticker.format == discord.StickerFormatType.gif else 'image/png'
                source = f'data:{mime};base64,' + base64.b64encode(data).decode('ascii')
        except (discord.DiscordException, OSError, asyncio.TimeoutError):
            log.warning('Не удалось загрузить стикер %s', sticker.id)
    if len(cache) < 32:
        cache[sticker.id] = source
    return source


async def content(m, sticker_cache, invite_cache, attachment_budget):
    rendered_media = set()
    attachments = {attachment_key(a.url) or a.url: a for a in m.attachments}
    names = {u.id: u.display_name for u in m.mentions}
    roles = {r.id: r for r in m.role_mentions}
    channels = {c.id: c for c in m.channel_mentions}
    previews = []
    for embed in m.embeds:
        image, thumbnail = embed.image.url, embed.thumbnail.url
        video = embed.video.url if embed.type == 'gifv' else None
        # GIF previews can contain both a still thumbnail and an animated source.
        animated = next((url for url in (image, thumbnail) if url and media_extension(url) == '.gif'), None)
        preview = animated or video or image or thumbnail
        if preview:
            previews.append((embed.url, preview, preview == video))

    def render_media(url, video=False, *, embedded=None, link=None, label='Изображение'):
        key = attachment_key(url) or url
        if key in rendered_media:
            return ''
        rendered_media.add(key)
        return media(url, video, embedded=embedded, link=link, label=label)

    def render_token(match):
        raw = match[0]
        if raw.startswith('<@&'):
            rid = int(raw[3:-1])
            role = roles.get(rid)
            color = f' style="color:{role.color}"' if role and role.color.value else ''
            return f'<mark{color}>@{escape(role.name if role else "роль " + str(rid))}</mark>'
        if raw.startswith('<@'):
            uid = int(raw[2:-1].lstrip('!'))
            return '<mark>@' + escape(names.get(uid, 'пользователь ' + str(uid))) + '</mark>'
        if raw.startswith('<#'):
            cid = int(raw[2:-1])
            channel = channels.get(cid)
            label = escape(channel.name if channel else 'канал ' + str(cid))
            if m.guild:
                return f'<mark><a href="https://discord.com/channels/{m.guild.id}/{cid}">#{label}</a></mark>'
            return f'<mark>#{label}</mark>'
        if raw.startswith(('<:', '<a:')):
            prefix, name, eid = raw[1:-1].split(':')
            return emoji_image(discord.PartialEmoji(name=name, id=int(eid), animated=prefix == 'a'))
        if raw.startswith('@'):
            return '<mark>' + escape(raw) + '</mark>'
        invite = INVITE.fullmatch(raw)
        if invite:
            url = escape(raw)
            info = invite_cache.get(invite[1])
            if info:
                guild, channel, voice = info
                label = 'Голосовой канал' if voice else 'Канал'
                return f'<a class="invite" href="{url}" rel="noreferrer"><small>Приглашение Discord</small><b>{escape(guild)}</b>{label}: {escape(channel)}<strong>Принять приглашение</strong></a>'
            return f'<a class="invite" href="{url}" rel="noreferrer"><small>Приглашение Discord</small><b>{url}</b><strong>Открыть приглашение</strong></a>'
        key = attachment_key(raw) or raw
        if key in attachments:
            return ''  # Use Discord's attachment metadata and signed URL below.
        ext = media_extension(raw)
        if ext in IMAGE_EXTENSIONS or ext in VIDEO_EXTENSIONS:
            return render_media(raw, ext in VIDEO_EXTENSIONS)
        for origin, preview, video in previews:
            if origin == raw and re.match(r'https?://', preview, re.I):
                if video:
                    break  # Keep the source link for video-backed previews.
                if (attachment_key(preview) or preview) not in attachments:
                    return render_media(preview, link=raw)
                break
        url = escape(raw)
        return f'<a href="{url}" rel="noreferrer">{url}</a>'

    parts = []
    pos = 0
    for match in TOKEN.finditer(m.content):
        invite = INVITE.fullmatch(match[0])
        if invite and invite[1] not in invite_cache and len(invite_cache) < 20:
            try:
                info = await asyncio.wait_for(bot.fetch_invite(invite[1], with_counts=False), timeout=5)
                if info is None:
                    invite_cache[invite[1]] = None
                else:
                    invite_cache[invite[1]] = (getattr(info.guild, 'name', 'Discord'), getattr(info.channel, 'name', 'Неизвестный'), getattr(info.channel, 'type', None) in (discord.ChannelType.voice, discord.ChannelType.stage_voice))
            except (discord.DiscordException, OSError, asyncio.TimeoutError):
                invite_cache[invite[1]] = None
        parts.append(escape(m.content[pos:match.start()]).replace('\n', '<br>'))
        parts.append(render_token(match))
        pos = match.end()
    parts.append(escape(m.content[pos:]).replace('\n', '<br>'))
    text = ''.join(parts)
    for a in m.attachments:
        ext = media_extension(a.filename)
        content_type = (a.content_type or '').split(';', 1)[0].strip().lower()
        if ext in IMAGE_EXTENSIONS or content_type.startswith('image/'):
            if (attachment_key(a.url) or a.url) not in rendered_media:
                embedded = await inline_attachment(a, attachment_budget)
                text += render_media(a.url, embedded=embedded, label=a.filename)
                if not embedded:
                    text += f'<small>Вложение по ссылке: <a href="{escape(a.url)}" rel="noreferrer">{escape(a.filename)}</a> (ссылка может истечь)</small>'
        elif ext in VIDEO_EXTENSIONS or content_type.startswith('video/'):
            text += render_media(a.url, True)
        elif a.url.startswith('https://'):
            text += f'<a class="file" href="{escape(a.url)}" download>Скачать {escape(a.filename)} · {a.size} байт</a>'
    for origin, preview, video in previews:
        if origin and (attachment_key(origin) or origin) in rendered_media:
            continue
        text += render_media(preview, video)
    for s in m.stickers:
        name = escape(s.name)
        url = escape(str(s.url))
        if s.format == discord.StickerFormatType.lottie:
            text += f'<a class="file" href="{url}">Анимированный стикер: {name} (Lottie)</a>'
        else:
            src = escape(await sticker_source(s, sticker_cache))
            text += f'<a href="{url}" rel="noreferrer"><img class="sticker" alt="Стикер: {name}" title="{name}" src="{src}"></a>'
    if m.reactions:
        text += '<div class="reactions">' + ''.join(f'<span class="reaction">{emoji_image(r.emoji)} {r.count}</span>' for r in m.reactions) + '</div>'
    return text


async def archive(ch, creator, end):
    body = io.BytesIO()
    previous = None
    count = 0
    previews = {}
    sticker_cache = {}
    invite_cache = {}
    attachment_budget = AttachmentBudget()
    async for m in ch.history(limit=None, oldest_first=True):
        if m.is_system() or m.author.id == bot.user.id:
            continue
        u = m.author
        count += 1
        date = stamp(m.created_at)
        block = ''
        if previous is None or previous.author.id != u.id or (m.created_at - previous.created_at).total_seconds() >= 300:
            color = getattr(u, 'color', None) or discord.Color.default()
            ink = str(color) if color.value else '#ffffff'
            block = ('</article>' if previous else '') + f'<article>{avatar(u)}<b style="color:{ink}">{escape(u.display_name)}</b> <time>{date}</time><section>'
        else:
            block = f'<section><time class="mini" title="{date}">{date[-5:]}</time>'
        if m.reference:
            ref = m.reference.resolved
            preview = previews.get(m.reference.message_id, 'Сообщение недоступно')
            if isinstance(ref, discord.Message):
                preview = ref.author.display_name + ': ' + (ref.clean_content[:120] or 'Вложение')
            block += '<aside>Ответ: ' + escape(preview) + '</aside>'
        previews[m.id] = u.display_name + ': ' + (m.clean_content[:120] or 'Вложение')
        body.write((block + await content(m, sticker_cache, invite_cache, attachment_budget) + '</section>').encode())
        previous = m
        if body.tell() > 10 * 1024 * 1024 - 8192:
            await creator.send(f'Voxly • Архив комнаты «{ch.name}» превышает лимит одного архива (10 МиБ).')
            return
    if not count:
        return
    name = escape(ch.name)
    head = f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer"><title>Voxly • {name}</title><style>{CSS}</style>'''.encode()
    transcript = f'''<header><strong>Voxly • Архив чата</strong><h1>{name}</h1>Создана: {stamp(ch.created_at)} · Закрыта: {stamp(end)} UTC · Сообщений: {count}<p>{avatar(creator)} Создатель: {escape(creator.display_name)}</p></header><main>'''.encode() + body.getvalue() + b'</article></main></html>'
    safe = re.sub(r'[^\w -]', '_', ch.name)[:70]
    try:
        token = await asyncio.to_thread(store_archive, head, transcript, f'Voxly_log_{safe}_{end:%Y-%m-%d}.html')
    except OSError as exc:
        log.error('Не удалось записать архив комнаты %s (код ОС: %s)', ch.id, exc.errno)
        await creator.send('Voxly • Не удалось записать архив на диск. Сообщите администратору бота.')
        return
    if not token:
        await creator.send('Voxly • Новый архив не сохранён: он превышает дисковую квоту в 2 ГБ.')
        return
    duration = str(end - ch.created_at).split('.')[0]
    link = f'{PUBLIC_BASE_URL}/archive/{token}'
    try:
        await creator.send(f'Voxly • Архив комнаты «{ch.name}» готов. Время работы: {duration}.\n\nВнимание: любой, у кого есть ссылка, сможет открыть и скачать архив. Не публикуйте её. Фиксированного срока хранения нет, но при заполнении хранилища старые архивы удаляются первыми.\n<{link}>', suppress_embeds=True)
    except discord.HTTPException:
        await asyncio.to_thread(remove_archive, token)
        raise


def archive_path(token):
    if ARCHIVE_TOKEN.fullmatch(token):
        directory = ARCHIVE_DIR / token
        if not directory.is_symlink():
            return next((p for p in directory.glob('Voxly_log_*.html') if not p.is_symlink() and p.is_file()), None)


def store_archive(head, transcript, filename):
    size = len(head) + len(transcript)
    if size > ARCHIVE_STORAGE_LIMIT:
        return None
    with archive_disk_lock:
        used = 0
        existing = []
        for directory in ARCHIVE_DIR.iterdir():
            path = archive_path(directory.name)
            if path:
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                used += stat.st_size
                existing.append((stat.st_mtime_ns, path, stat.st_size))
        while True:
            token = secrets.token_urlsafe(32)
            directory = ARCHIVE_DIR / token
            try:
                directory.mkdir(mode=0o700)
                break
            except FileExistsError:
                continue
        temporary = directory / '.pending'
        try:
            # Reserve space before writing so even the temporary file fits the quota.
            for _, path, old_size in sorted(existing):
                if used + size <= ARCHIVE_STORAGE_LIMIT:
                    break
                path.unlink(missing_ok=True)
                used -= old_size
                if not any(path.parent.iterdir()):
                    path.parent.rmdir()
            with temporary.open('xb') as file:
                file.write(head)
                file.write(transcript)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(directory / filename)
        except OSError:
            temporary.unlink(missing_ok=True)
            directory.rmdir()
            raise
        return token


def remove_archive(token):
    with archive_disk_lock:
        path = archive_path(token)
        if path:
            path.unlink(missing_ok=True)
            path.parent.rmdir()


def prepare_archive_directory():
    ARCHIVE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    for directory in ARCHIVE_DIR.iterdir():
        if ARCHIVE_TOKEN.fullmatch(directory.name) and not directory.is_symlink() and directory.is_dir():
            (directory / '.pending').unlink(missing_ok=True)
            if not any(directory.iterdir()):
                directory.rmdir()


async def serve_archive(request):
    token = request.match_info.get('token', '')
    path = await asyncio.to_thread(archive_path, token)
    if not path:
        return web.Response(status=404, text='Voxly • Архив не найден.', headers=ARCHIVE_HEADERS)
    headers = ARCHIVE_HEADERS.copy()
    if request.match_info.get('action') == 'download':
        headers['Content-Disposition'] = f"attachment; filename=Voxly_log.html; filename*=UTF-8''{quote(path.name, safe='')}"
        headers['Content-Type'] = 'text/html; charset=utf-8'
        return web.FileResponse(path, headers=headers)
    banner = f'<div class="voxly-warning" role="note"><b>Внимание:</b> любой, у кого есть ссылка, может открыть и скачать этот архив. Не публикуйте её. Фиксированного срока хранения нет, но при заполнении хранилища старые архивы удаляются первыми.<br><a class="voxly-save" href="/archive/{token}/download">Сохранить HTML</a></div>'.encode()
    headers['Content-Type'] = 'text/html; charset=utf-8'
    response = web.StreamResponse(headers=headers)
    try:
        source = path.open('rb')
    except FileNotFoundError:
        return web.Response(status=404, text='Voxly • Архив не найден.', headers=ARCHIVE_HEADERS)
    with source:
        await response.prepare(request)
        if request.method != 'HEAD':
            first = await asyncio.to_thread(source.read, 64 * 1024)
            await response.write(first.replace(b'</style>', b'</style>' + banner, 1))
            while chunk := await asyncio.to_thread(source.read, 64 * 1024):
                await response.write(chunk)
    await response.write_eof()
    return response


@dataclass
class Room:
    creator: int
    owner: int
    queue: dict = field(default_factory=dict)
    panel: int = 0
    timer: asyncio.Task | None = None
    cleanup: asyncio.Task | None = None
    claim: bool = False
    closing: bool = False
    delivered: bool = False

    def cancel(self):
        if self.timer and self.timer is not asyncio.current_task():
            self.timer.cancel()
        self.timer = None
        self.claim = False


def here(ch, uid):
    return next((m for m in ch.members if m.id == uid), None)


async def access(ch, user, **changes):
    ow = ch.overwrites_for(user)
    ow.update(**changes)
    await ch.set_permissions(user, overwrite=None if ow.is_empty() else ow, reason='Voxly')


async def panel(ch, r):
    embed = discord.Embed(title='Voxly • Управление комнатой', color=0x5865F2,
                          description=f'Владелец: <@{r.owner}>\n\nНастройте комнату, доступ и качество звука кнопками ниже.\nПосле 5 минут отсутствия владельца у участников есть минута, чтобы забрать права.')
    embed.set_footer(text=f'Voxly • Создатель: {r.creator}')
    if r.panel:
        try:
            await ch.get_partial_message(r.panel).edit(embed=embed, view=Panel())
            return
        except discord.NotFound:
            pass
    r.panel = (await ch.send(embed=embed, view=Panel())).id


async def transfer(ch, r, target):
    await access(ch, target, connect=True, view_channel=True)
    r.owner = target.id
    r.cancel()
    try:
        await panel(ch, r)
    except discord.HTTPException:
        log.exception('Не удалось обновить панель %s', ch.id)
    try:
        await ch.send(f'Voxly • Новый владелец комнаты: {target.mention}.')
    except discord.HTTPException:
        log.exception('Не удалось объявить о смене владельца %s', ch.id)


async def absence(ch, r):
    await asyncio.sleep(300)
    async with lock:
        if here(ch, r.owner) or not ch.members:
            return
        r.claim = True
    await asyncio.sleep(60)
    while r.claim:
        async with lock:
            if not r.claim or here(ch, r.owner):
                return
            for uid in r.queue:
                member = here(ch, uid)
                if member and not member.bot:
                    try:
                        await transfer(ch, r, member)
                    except discord.HTTPException:
                        log.exception('Повтор передачи')
                    break
        if r.claim:
            await asyncio.sleep(30)


def forget(cid):
    r = rooms.pop(cid, None)
    if r:
        r.cancel()
        if r.cleanup and r.cleanup is not asyncio.current_task():
            r.cleanup.cancel()


async def close_room(ch, r):
    end = discord.utils.utcnow()
    while rooms.get(ch.id) is r and r.closing:
        try:
            if not r.delivered:
                try:
                    async with archive_slot:
                        creator = ch.guild.get_member(r.creator) or await bot.fetch_user(r.creator)
                        await archive(ch, creator, end)
                except (discord.Forbidden, discord.NotFound, ValueError):
                    log.warning('Архив недоступен: %s', ch.id, exc_info=True)
                except discord.HTTPException as exc:
                    if exc.status >= 500:
                        raise
                    log.exception('Ошибка архива')
                r.delivered = True
            async with lock:
                if ch.members or not r.closing or rooms.get(ch.id) is not r:
                    return
                try:
                    await ch.delete(reason='Voxly • Комната пуста')
                except discord.NotFound:
                    pass
                forget(ch.id)
                return
        except Exception:
            log.exception('Повтор закрытия %s через минуту', ch.id)
            await asyncio.sleep(60)


def sync(ch, r):
    present = {m.id for m in ch.members}
    for uid in list(r.queue):
        if uid not in present:
            del r.queue[uid]
    for m in ch.members:
        r.queue.setdefault(m.id, time.monotonic())
    if not present:
        r.cancel()
        if not r.closing:
            r.closing = True
            r.cleanup = asyncio.create_task(close_room(ch, r))
        return
    if r.closing:
        if r.cleanup:
            r.cleanup.cancel()
            r.cleanup = None
        r.closing = r.delivered = False
    if r.owner in present:
        r.cancel()
    elif not r.timer or r.timer.done():
        r.timer = asyncio.create_task(absence(ch, r))


class Settings(discord.ui.Modal):
    def __init__(self, key):
        super().__init__(title='Voxly • Настройки')
        self.key = key
        rename = key == 'name'
        self.value = discord.ui.TextInput(label='Название комнаты' if rename else 'Лимит от 0 до 99 (0 без лимита)', min_length=1, max_length=100 if rename else 2)
        self.add_item(self.value)

    async def on_submit(self, interaction):
        await handle(interaction, self.key, self.value.value.strip())


class Picker(discord.ui.View):
    def __init__(self, key):
        super().__init__(timeout=90)
        if key == 'rate':
            options = [discord.SelectOption(label=f'{n} кбит/с ({label})', value=str(n)) for n, label in zip((64, 96, 128, 256), ('Эконом', 'Стандарт', 'Высокое', 'Максимум'))]
            select = discord.ui.Select(placeholder='Качество звука', options=options)
        else:
            select = discord.ui.UserSelect(placeholder='Выберите участника')

        async def selected(i):
            await handle(i, key, select.values[0])
        select.callback = selected
        self.add_item(select)


class Panel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for row, actions in enumerate((
            [('name', 'Переименовать'), ('limit', 'Лимит'), ('rate', 'Битрейт')],
            [('connect', 'Закрыть / Открыть'), ('view_channel', 'Скрыть / Показать'), ('permit', 'Пустить друга')],
            [('kick', 'Выгнать'), ('ban', 'Бан / Разбан'), ('transfer', 'Передать права'), ('claim', 'Забрать права')],
        )):
            for key, label in actions:
                style = discord.ButtonStyle.danger if key in ('kick', 'ban') else discord.ButtonStyle.primary if row == 0 else discord.ButtonStyle.secondary
                button = discord.ui.Button(label=label, custom_id='voxly:' + key, row=row, style=style)
                button.callback = self.click
                self.add_item(button)

    async def click(self, i):
        await handle(i, i.data['custom_id'].split(':')[1])


async def handle(i, key, value=None):
    ch = bot.get_channel(i.channel_id)

    async def reply(text, **kwargs):
        send = i.followup.send if i.response.is_done() else i.response.send_message
        await send(text, ephemeral=True, **kwargs)

    def allowed():
        r = rooms.get(i.channel_id)
        return isinstance(ch, discord.VoiceChannel) and ready.is_set() and r and not r.closing and (r.owner == i.user.id or key == 'claim')

    if not allowed():
        return await reply('Управление доступно только владельцу активной комнаты.')
    if value is None and key in ('name', 'limit'):
        return await i.response.send_modal(Settings(key))
    if value is None and key in ('permit', 'ban', 'kick', 'transfer', 'rate'):
        prompt = 'Выберите участника этой комнаты.' if key in ('kick', 'transfer') else 'Выберите вариант.'
        return await reply(prompt, view=Picker(key))
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        async with lock:
            if not allowed():
                return await reply('Права изменились или комната закрыта.')
            r = rooms[ch.id]
            if key == 'claim':
                if not r.claim or not here(ch, i.user.id) or here(ch, r.owner):
                    return await reply('Захват доступен внутри комнаты после 5 минут отсутствия владельца.')
                await transfer(ch, r, i.user)
            elif key == 'name':
                if not 1 <= len(value) <= 100:
                    return await reply('Введите от 1 до 100 символов.')
                await ch.edit(name=value)
            elif key == 'limit':
                if not re.fullmatch('[0-9]{1,2}', value):
                    return await reply('Введите число от 0 до 99.')
                await ch.edit(user_limit=int(value))
            elif key == 'rate':
                rate = min(int(value)*1000, int(ch.guild.bitrate_limit))
                await ch.edit(bitrate=rate)
                return await reply(f'Битрейт: {rate/1000:g} кбит/с с учётом лимита сервера.')
            elif key in ('connect', 'view_channel'):
                role = ch.guild.default_role
                enabled = getattr(ch.overwrites_for(role), key) is False
                await access(ch, role, **{key: enabled})
                return await reply(('Вход' if key == 'connect' else 'Показ комнаты') + (' разрешён.' if enabled else ' запрещён.'))
            else:
                target = ch.guild.get_member(value.id) or await ch.guild.fetch_member(value.id)
                if target.id in (r.owner, bot.user.id):
                    return await reply('Нельзя выбрать владельца или Voxly.')
                if key in ('kick', 'transfer') and not here(ch, target.id):
                    return await reply('Выбранный участник не находится в комнате.')
                if key == 'transfer':
                    if target.bot:
                        return await reply('Нельзя передать комнату боту.')
                    await transfer(ch, r, target)
                elif key == 'kick':
                    await target.move_to(None)
                elif key == 'permit':
                    await access(ch, target, connect=True, view_channel=True)
                elif key == 'ban':
                    banned = ch.overwrites_for(target).connect is False
                    await access(ch, target, connect=None if banned else False)
                    if not banned and here(ch, target.id):
                        await target.move_to(None)
                    return await reply('Запрет снят.' if banned else 'Вход запрещён.')
        await reply('Voxly • Настройки обновлены.')
    except discord.HTTPException:
        log.exception('Ошибка панели')
        await reply('Discord отклонил действие. Проверьте права бота и лимиты сервера.')


class Voxly(discord.Client):
    async def setup_hook(self):
        self.add_view(Panel())
        public = urlsplit(PUBLIC_BASE_URL)
        if (not public.hostname or public.username is not None or public.path or public.query or public.fragment
                or (public.scheme != 'https' and not (public.scheme == 'http' and public.hostname in ('localhost', '127.0.0.1', '::1')))):
            raise ValueError('PUBLIC_BASE_URL должен содержать только HTTPS-адрес домена, без пути; HTTP допустим для localhost.')
        await asyncio.to_thread(prepare_archive_directory)
        app = web.Application()
        async def alive(request):
            return web.Response(text='Voxly работает!')
        app.router.add_get('/archive/{token}', serve_archive)
        app.router.add_get('/archive/{token}/{action:download}', serve_archive)
        app.router.add_get('/archive', serve_archive)
        app.router.add_get('/archive/{invalid:.*}', serve_archive)
        app.router.add_get('/{path:.*}', alive)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, '0.0.0.0', int(os.getenv('PORT', '8080'))).start()

    async def close(self):
        if hasattr(self, 'runner'):
            await self.runner.cleanup()
        await super().close()


intents = discord.Intents.none()
intents.guilds = intents.voice_states = intents.messages = intents.message_content = intents.members = True
bot = Voxly(intents=intents, allowed_mentions=discord.AllowedMentions.none())


@bot.event
async def on_ready():
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name='голосовые комнаты | Voxly'))
    async with lock:
        trigger = bot.get_channel(TRIGGER_CHANNEL_ID)
        if not isinstance(trigger, discord.VoiceChannel):
            log.error('Не найден голосовой канал-триггер')
            ready.set()
            return
        for cid in list(rooms):
            if not bot.get_channel(cid):
                forget(cid)
        for ch in trigger.guild.voice_channels:
            if ch.id == trigger.id or ch.category_id != trigger.category_id:
                continue
            if ch.id in rooms:
                sync(ch, rooms[ch.id])
                continue
            if not any(isinstance(m, discord.Member) and ow.connect is True for m, ow in ch.overwrites.items()):
                continue
            try:
                async for msg in ch.history(limit=None, oldest_first=True):
                    if msg.author.id != bot.user.id or not msg.embeds:
                        continue
                    match = re.fullmatch(r'Voxly • Создатель: (\d+)', msg.embeds[0].footer.text or '')
                    if not match or not any(c.custom_id == 'voxly:claim' for row in msg.components if hasattr(row, 'children') for c in row.children if hasattr(c, 'custom_id')):
                        continue
                    creator = int(match[1])
                    first = next((m for m in ch.members if not m.bot), None)
                    owner = first.id if first else creator
                    r = rooms[ch.id] = Room(creator, owner, panel=msg.id)
                    sync(ch, r)
                    if first:
                        await access(ch, first, connect=True, view_channel=True)
                        await panel(ch, r)
                    break
            except discord.HTTPException:
                log.exception('Ошибка восстановления %s', ch.id)
        ready.set()
        log.info('Voxly готов')


@bot.event
async def on_guild_channel_delete(channel):
    forget(channel.id)


@bot.event
async def on_voice_state_update(member, before, after):
    if before.channel == after.channel:
        return
    await ready.wait()
    async with lock:
        for ch in (before.channel, after.channel):
            if ch and ch.id in rooms:
                sync(ch, rooms[ch.id])
        trigger = after.channel
        if member.bot or not trigger or trigger.id != TRIGGER_CHANNEL_ID or not here(trigger, member.id):
            return
        now = time.monotonic()
        if cooldowns.get(member.id, 0) > now:
            return
        cooldowns[member.id] = now + 10
        asyncio.get_running_loop().call_later(10, cooldowns.pop, member.id, None)
        overrides = trigger.category.overwrites if trigger.category else {}
        overrides.setdefault(member, discord.PermissionOverwrite()).update(connect=True, view_channel=True)
        overrides.setdefault(trigger.guild.me, discord.PermissionOverwrite()).update(view_channel=True, connect=True, send_messages=True, read_message_history=True, embed_links=True, manage_channels=True, manage_roles=True, move_members=True)
        ch = await trigger.guild.create_voice_channel(f'Комната {member.display_name}'[:100], category=trigger.category, overwrites=overrides)
        r = rooms[ch.id] = Room(member.id, member.id, {member.id: now})
        try:
            # Записываем метку восстановления до перемещения пользователя.
            await panel(ch, r)
            if not here(trigger, member.id):
                sync(ch, r)
                return
            await member.move_to(ch)
        except discord.HTTPException:
            sync(ch, r)
            raise


if __name__ == '__main__':
    if not TRIGGER_CHANNEL_ID:
        raise SystemExit('Укажите TRIGGER_CHANNEL_ID')
    token = os.getenv('DISCORD_TOKEN', '').strip()
    if not token:
        raise SystemExit('Укажите DISCORD_TOKEN')
    bot.run(token)
