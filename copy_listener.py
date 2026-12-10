#!/usr/bin/env python3
"""
copy_listener.py — 把喜欢的帖子转发给这个号，它就自动搬运

两种用法，不用发链接：
  A) 有小号：小号常驻跑着，你把喜欢的帖子转发给小号
  B) 没小号：用主号自己跑，把喜欢的帖子转发到自己的“收藏夹”
     （Saved Messages），它就自动搬。不用小号，也不用发链接。

用法 B（没小号时用这个）：
  python3 copy_listener.py --self-mode \
      --api-id 12345678 --api-hash "xxxx"
  启动后在收藏夹发 /set_dest @你的频道 来设目标频道，
  也可以启动时直接加 --dest-channel "@你的频道"。
  然后在手机里把喜欢的帖子转发到“收藏夹”就行。

用法 A（有小号时用这个）：
  python3 copy_listener.py --dest-channel "@你的频道" --master-id 123456789 \
      --api-id 12345678 --api-hash "xxxx"
  然后把喜欢的帖子转发给小号。

搬完它会在收藏夹/私聊里回你：完成，新帖 ID、搬了多少组评论。
源帖没有评论串时也照样搬帖子本身（单视频、多图相册都行），
只是在目标频道里那条新帖的评论区是空的。

在 Telegram 里就能换目标频道，不用上服务器：
  /set_dest @你的新频道     换目标频道，之后转发的都搬到新频道
  /dest                     看当前目标频道是哪个
  /help                     看用法

为什么必须用用户号，不用 Bot 号：
  读评论串、发评论串都要用 GetDiscussionMessage / GetReplies，
  这两个接口只允许用户号调用，Bot 号做不了。转发给 Bot 号也搬不了评论。

风险提醒：
  用主号跑就是用主号做自动化，量大了容易被限流。先拿一两条测试，
  别一次搬太多；能接受这个风险再用主号跑，稳妥起见还是建议用小号。

缓存限制（防爆盘）：
  每发完一个文件/一批就立即删本地缓存，不等到最后才删，
  磁盘上最多只有当前这一批。单个文件超 --max-file-mb（默认 10240MB，10G）
  就跳过；一批总大小超 --max-cache-mb（默认 10240MB，10G）就改一张一张发；
  磁盘剩余小于 --min-free-mb（默认 500MB）就直接停。

流量限制（防超服务器总流量）：
  商家双向计费：每个文件下载 1 遍 + 上传 1 遍，流量按文件大小 x 2 算；
  只算出站的商家用 --traffic-mode out，改成 x 1。
  --traffic-limit-gb 每月限额，默认 6000（6T），0 = 不限。
  用量存在 traffic.json 里，按设置的重置日自动清零，跨重启不丢。
  默认每月 1 号清零，启动时加 --traffic-reset-day 15 就改成每月 15 号，
  或在 Telegram 里发 /set_traffic_day 15。
  Telegram 里发 /traffic 可随时查本账期已用 / 还剩多少。
  每天早上 8 点（北京时间）自动往收藏夹推一条昨日统计：
  昨日用了多少、本月累计用了多少、还剩多少。
  发 /today 可随时查当日用了多少。
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

from telethon import Button, TelegramClient, events
from telethon.errors import FloodWaitError, SessionPasswordNeededError
from telethon.tl import functions as _tl_functions
from telethon.tl import types as _tl_types
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.messages import GetDiscussionMessageRequest
from telethon.tl.types import DocumentAttributeVideo, PeerChannel
from telethon.utils import is_video as _telethon_is_video

DEST_FILE = Path("dest_channel.txt")
SETTINGS_FILE = Path("settings.json")


def load_dest_from_file():
    try:
        return DEST_FILE.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def save_dest_to_file(value):
    DEST_FILE.write_text(str(value), encoding="utf-8")


def load_settings():
    """settings.json：绑定频道 + 全部可改设置，重启也记得住。"""
    try:
        d = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except (OSError, ValueError, TypeError):
        pass
    return {}


def save_settings(d):
    try:
        SETTINGS_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def parse_dest(value: str):
    value = value.strip()
    try:
        return int(value)
    except ValueError:
        return value


def parse_link(link: str):
    link = link.strip()
    # tg://openmessage?user_id=...&message_id=...（Bot/私聊里的单条消息）
    m = re.search(r"tg://openmessage\?user_id=(\d+)&message_id=(\d+)", link)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(?:t\.me|telegram\.me)/c/(\d+)/(\d+)", link)
    if m:
        return int("-100" + m.group(1)), int(m.group(2))
    m = re.search(r"(?:t\.me|telegram\.me)/([^/]+)/(\d+)", link)
    if m:
        return m.group(1), int(m.group(2))
    return None, None


def parse_range(text: str):
    """一条消息里有两个 tg://openmessage 链接（同一个 user_id）时，
    返回 (user_id, 起始消息号, 结束消息号)，否则返回 None。
    用首尾两个链接按号段取一段消息，中间的都算上。"""
    ms = re.findall(r"tg://openmessage\?user_id=(\d+)&message_id=(\d+)", text or "")
    if len(ms) < 2:
        return None
    if len({int(u) for u, _ in ms}) != 1:
        return None
    ids = sorted(int(i) for _, i in ms)
    return int(ms[0][0]), ids[0], ids[-1]


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def group_comments(messages):
    groups, current, current_gid = [], [], None
    for msg in messages:
        gid = getattr(msg, "grouped_id", None)
        if gid and gid == current_gid:
            current.append(msg)
        else:
            if current:
                groups.append(current)
            current = [msg]
            current_gid = gid if gid else None
    if current:
        groups.append(current)
    return groups


def author_name(msg):
    sender = getattr(msg, "sender", None)
    if sender is None:
        return ""
    first = getattr(sender, "first_name", "") or ""
    last = getattr(sender, "last_name", "") or ""
    return (first + " " + last).strip() or getattr(sender, "username", "") or ""


def extract_buttons(msg):
    """源帖下面的 inline 按钮（第 3 种）：只搬 URL 按钮，回调按钮搬不了就跳过。
    返回 Telethon 的 Button 列表，没有就返回 None。"""
    markup = getattr(msg, "reply_markup", None)
    if not markup or not getattr(markup, "rows", None):
        return None
    rows = []
    for row in markup.rows:
        brow = []
        for b in getattr(row, "buttons", []):
            url = getattr(b, "url", None)
            text = getattr(b, "text", "") or ""
            if url and text:
                brow.append(Button.url(text, url))
        if brow:
            rows.append(brow)
    return rows or None


def raw_text_of(msg):
    """原始文字（不带 Markdown 符号）：Telethon 的 .text 会把格式渲染成 ** 和 [文字](链接)，
    直接拿它当标题发过去就会原样显示出来；.raw_text / .message 才是原始文字，
    entities 的 offset 也是按它算的，两者要配对用。"""
    if msg is None:
        return ""
    t = getattr(msg, "raw_text", None)
    if t is None:
        t = getattr(msg, "message", None) or ""
    return t or ""


def extract_entities(msg):
    """原帖标题里的全部格式，原样搬：加粗、斜体、引用块、隐藏链接、话题、@、链接等都留着，
    这样排版和原帖一样。只在发送失败时才降级（见 _send_file / _send_message）。"""
    ents = getattr(msg, "entities", None)
    if not ents:
        return None
    return list(ents)


def _video_thumb_attrs(path):
    """给视频补封面和真实时长/宽高，返回 (封面路径, [DocumentAttributeVideo])。

    Telethon 自带的解析器（hachoir）读不出某些 .MOV（HEVC、信息块 moov 在文件尾），
    上传时就按时长 0、宽高 1x1 发，Telegram 服务器也生成不出封面，客户端显示空白。
    这里用 ffprobe 读真实信息、ffmpeg 截第 1 秒那帧当封面（320 以内、小于 200KB）。
    哪一步失败都返回 (None, None) 或 (None, 属性)，调用方按原来那样发，不会因此失败。
    """
    try:
        p = str(path)
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-show_entries", "format=duration",
             "-of", "json", p],
            capture_output=True, text=True, timeout=30)
        info = json.loads(r.stdout or "{}")
        stream = (info.get("streams") or [{}])[0]
        w = int(stream.get("width") or 0)
        h = int(stream.get("height") or 0)
        dur = float((info.get("format") or {}).get("duration") or 0)
        if not w or not h:
            return None, None
        attrs = [DocumentAttributeVideo(
            duration=int(round(dur)) or 1, w=w, h=h, supports_streaming=True)]
        thumb = str(Path(p).with_name(Path(p).name + ".thumb.jpg"))
        made = False
        for ss in ("1", "0"):
            r2 = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", ss, "-i", p,
                 "-frames:v", "1", "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
                 "-q:v", "5", thumb],
                capture_output=True, text=True, timeout=120)
            if r2.returncode == 0 and Path(thumb).exists() and Path(thumb).stat().st_size > 0:
                made = True
                break
        if not made:
            return None, attrs
        if Path(thumb).stat().st_size > 200 * 1024:
            r3 = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", "1", "-i", p,
                 "-frames:v", "1", "-vf", "scale=256:256:force_original_aspect_ratio=decrease",
                 "-q:v", "8", thumb],
                capture_output=True, text=True, timeout=120)
            if r3.returncode != 0 or not Path(thumb).exists():
                return None, attrs
        return thumb, attrs
    except Exception as e:
        print(f"  [封面] 生成失败（{e}），按无封面发", flush=True)
        return None, None


def _install_video_thumb_hook(client):
    """包一层 client._file_to_media：发视频文件时自动补封面和真实属性。

    直接传 thumb=/attributes= 给 send_file 只对单文件生效，相册那条路
    （Telethon 的 _send_album）根本不透传这两个参数，所以在这里统一拦截最稳，
    单发和相册、预览和评论区都覆盖。没装 ffmpeg 或生成失败时原样发。
    """
    orig = client._file_to_media

    async def _file_to_media_with_thumb(file, *args, **kwargs):
        thumb = None
        _cached = None
        try:
            if kwargs.get("thumb") is None and kwargs.get("attributes") is None \
                    and not kwargs.get("force_document") \
                    and not kwargs.get("video_note") and not kwargs.get("voice_note"):
                # 并行上传过的 InputFile：本地路径拿不到，封面是上传时预生成好的，按 file_id 取
                _fid = getattr(file, "id", None)
                if _fid is not None and _fid in _parallel_upload_attrs:
                    _cached = _parallel_upload_attrs.pop(_fid)
                    thumb, attrs = _cached
                    if thumb:
                        kwargs["thumb"] = thumb
                    if attrs:
                        kwargs["attributes"] = attrs
                else:
                    p = file if isinstance(file, (str, Path)) else getattr(file, "name", None)
                    if p and isinstance(p, (str, Path)) and _telethon_is_video(str(p)):
                        thumb, attrs = _video_thumb_attrs(p)
                        if thumb:
                            kwargs["thumb"] = thumb
                        if attrs:
                            kwargs["attributes"] = attrs
        except Exception:
            pass
        try:
            return await orig(file, *args, **kwargs)
        finally:
            if thumb:
                try:
                    Path(thumb).unlink()
                except Exception:
                    pass

    client._file_to_media = _file_to_media_with_thumb


async def _send_file(client, dest, files, caption=None, entities=None, buttons=None,
                     comment_to=None, what="发送"):
    """发文件：先带全部格式发，Telegram 不认这组格式就自动降级发纯文字，不会整条失败。
    取消和限流不降级，原样往外抛。大文件（>=5MB）先 4 线程并行传完再发。"""
    kwargs = {"caption": caption, "formatting_entities": entities, "parse_mode": None,
              "buttons": buttons}
    if comment_to is not None:
        kwargs["comment_to"] = comment_to
    # 大文件先并行上传，拿到 InputFile 再发；小文件直接传路径
    _flist = files if isinstance(files, (list, tuple)) else [files]
    _up = []
    for _f in _flist:
        try:
            _up.append(await _upload_parallel(client, _f))
        except (asyncio.CancelledError, CancelledJob, FloodWaitError):
            raise
        except Exception:
            _up.append(_f)
    _send_files = _up[0] if len(_up) == 1 and not isinstance(files, (list, tuple)) else _up
    try:
        return await send_with_floodwait(
            lambda: client.send_file(dest, _send_files, **kwargs), what)
    except (asyncio.CancelledError, CancelledJob, FloodWaitError):
        raise
    except Exception as e:
        if entities is None:
            raise
        print(f"[格式] 带格式发送失败（{e}），改纯文字重发", flush=True)
        kwargs["formatting_entities"] = None
        return await send_with_floodwait(
            lambda: client.send_file(dest, _send_files, **kwargs), what + "（纯文字）")


async def _send_message(client, dest, text, entities=None, buttons=None,
                        comment_to=None, what="发送"):
    """发文字：同 _send_file，先带格式，失败降级纯文字。"""
    kwargs = {"formatting_entities": entities, "parse_mode": None, "buttons": buttons}
    if comment_to is not None:
        kwargs["comment_to"] = comment_to
    try:
        return await send_with_floodwait(
            lambda: client.send_message(dest, text, **kwargs), what)
    except (asyncio.CancelledError, CancelledJob, FloodWaitError):
        raise
    except Exception as e:
        if entities is None:
            raise
        print(f"[格式] 带格式发送失败（{e}），改纯文字重发", flush=True)
        kwargs["formatting_entities"] = None
        return await send_with_floodwait(
            lambda: client.send_message(dest, text, **kwargs), what + "（纯文字）")


async def send_with_floodwait(coro_factory, what="发送"):
    for attempt in range(5):
        try:
            return await coro_factory()
        except FloodWaitError as e:
            wait = e.seconds + 5
            print(f"[限流] {what} FloodWait，等 {wait} 秒", flush=True)
            await asyncio.sleep(wait)
    return await coro_factory()


def delete_files(paths):
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass


def msg_file_size_mb(msg):
    f = getattr(msg, "file", None)
    if f is None or getattr(f, "size", None) is None:
        return 0
    return f.size / (1024 * 1024)


# 并行下载线程数：文件 >= 5MB 时用 4 个连接同时下，小文件走单连接
PARALLEL_THREADS = 4
PARALLEL_MIN_MB = 5
# 并行上传时预生成的视频封面/属性：file_id -> (thumb_path, attrs)
# send_file 拿到 InputFile 后 _file_to_media 拿不到本地路径，封面生成不了，
# 所以上传时先生成好存这里，hook 里按 file_id 取出来用。
_parallel_upload_attrs = {}


def _file_fp(msg):
    """文件的指纹：同一文件不管谁传、传几次，Telegram 给的 id 都一样，
    不用下载就能比对去重。照片用 photo id，视频/文件用 document id；
    同一张图不同尺寸是同一个 photo id，也能认出来。"""
    try:
        _p = getattr(msg, "photo", None)
        if _p is not None and getattr(_p, "id", None):
            return ("photo", _p.id)
    except Exception:
        pass
    try:
        _d = getattr(msg, "document", None)
        if _d is not None and getattr(_d, "id", None):
            return ("doc", _d.id)
    except Exception:
        pass
    return None


_MIME_EXT = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
    "video/x-ms-wmv": ".wmv",
    "video/3gpp": ".3gp",
    "video/mp2t": ".ts",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/heic": ".heic",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "audio/opus": ".opus",
}


def _dl_name(msg):
    """下载用的文件名：优先用源文件名；没有就用 file_{id}；
    没有后缀时按 mime_type 补一个（视频补 .mp4 等）。
    没有后缀时 Telegram 靠后缀认不出是视频，会当成通用文件发，
    封面和可播属性也加不上，所以这里必须补上。"""
    f = getattr(msg, "file", None)
    _name = getattr(f, "name", None) or f"file_{msg.id}"
    if "." in Path(_name).name:
        return _name
    _mime = (getattr(f, "mime_type", "") or "").lower()
    _ext = _MIME_EXT.get(_mime)
    if _ext is None and _mime.startswith("video/"):
        _ext = ".mp4"
    if _ext is None and _mime.startswith("image/"):
        _ext = ".jpg"
    if _ext is None and _mime.startswith("audio/"):
        _ext = ".mp3"
    return _name + (_ext or "")


async def _dl_once(dl_client, msg, file):
    """下载一条消息的媒体（一次）。文件 >= 5MB 时用 4 个连接并行下（快 2-4 倍），
    小文件走 Telethon 默认的单连接下载。`file` 的用法和 download_media 一样，
    可以是目录（按原文件名存）或具体路径。返回下载到的文件路径，没有媒体返回 None。"""
    import os
    _size = getattr(getattr(msg, "file", None), "size", 0) or 0
    if _size < PARALLEL_MIN_MB * 1024 * 1024:
        return await dl_client.download_media(msg, file=file)
    # 大文件：4 线程并行下载，分 4 段同时下，写到同一文件的不同偏移处
    _is_dir = False
    try:
        _is_dir = os.path.isdir(str(file))
    except (TypeError, ValueError):
        _is_dir = False
    if _is_dir:
        _fname = _dl_name(msg)
        _out = os.path.join(str(file), _fname)
    else:
        _out = str(file)
    _threads = PARALLEL_THREADS
    _chunk = 512 * 1024  # 每段按 512KB 对齐
    _part = ((_size + _threads - 1) // _threads + _chunk - 1) // _chunk * _chunk
    # 先建空文件，再由 4 个任务分别写各自的段
    open(_out, "wb").close()

    async def _dl_part(_idx):
        _start = _idx * _part
        if _start >= _size:
            return
        _end = min(_start + _part, _size)
        _n = (_end - _start + _chunk - 1) // _chunk
        with open(_out, "r+b") as _f:
            _f.seek(_start)
            async for _c in dl_client.iter_download(
                    msg, offset=_start, limit=_n,
                    chunk_size=_chunk, request_size=_chunk):
                _f.write(_c)

    await asyncio.gather(*[_dl_part(i) for i in range(_threads)])
    return _out


async def _dl_media(dl_client, msg, file):
    """下载一条消息的媒体，带就地重试。下载失败就地重试 5 次（每次隔 3 秒），不挪到最后——放最后会打乱顺序，
    失败的照片会跑到所有视频后面去。5 次都失败才记失败、跳过这张，继续搬下一张。
    取消和 FloodWait 不重试，直接往上抛。返回下载到的文件路径，失败返回 None。
    文件引用过期时（大单子下到后面，扫帖时拿到的引用过期了），先重新取一次消息拿新引用再下，
    光重试同一个过期引用是没用的。"""
    _last_e = None
    for _attempt in range(5):
        try:
            return await _dl_once(dl_client, msg, file)
        except (asyncio.CancelledError, FloodWaitError):
            raise
        except Exception as e:
            # 文件引用过期：重试同一个过期引用没用，先重新取一次消息拿新引用
            _em = str(e).lower()
            if "file reference" in _em and "expired" in _em:
                try:
                    _peer = getattr(msg, "peer_id", None)
                    _fresh = await dl_client.get_messages(_peer, ids=msg.id) if _peer is not None else None
                    if _fresh is not None:
                        msg = _fresh
                        print(f"  文件引用过期（消息 {msg.id}），已重新取消息，马上再试", flush=True)
                        continue
                except (asyncio.CancelledError, FloodWaitError):
                    raise
                except Exception:
                    pass
            _last_e = e
            if _attempt < 4:
                print(f"  下载失败（消息 {getattr(msg, 'id', '?')}，{e}），3 秒后重试（第 {_attempt + 2}/5 次）", flush=True)
                await asyncio.sleep(3)
    print(f"  下载失败（消息 {getattr(msg, 'id', '?')}，{_last_e}），5 次都失败，跳过这张", flush=True)
    return None


async def _upload_parallel(client, file_path):
    """上传一个本地文件。文件 >= 5MB 时用 4 个连接并行传（快 2-4 倍），
    小文件直接返回原路径，让 send_file 走默认单连接上传。
    大文件返回 InputFile / InputFileBig（已传完），send_file 传它就不再重复上传。"""
    import os
    _p = str(file_path)
    _size = os.path.getsize(_p)
    if _size < PARALLEL_MIN_MB * 1024 * 1024:
        return _p
    _chunk = 512 * 1024  # 每段 512KB
    _part_count = (_size + _chunk - 1) // _chunk
    _is_big = _size > 10 * 1024 * 1024
    _file_id = int.from_bytes(os.urandom(8), "big") & 0x7FFFFFFFFFFFFFFF
    _name = os.path.basename(_p)
    # 小文件（<=10MB）要 MD5；大文件不用
    _md5 = None
    if not _is_big:
        _h = hashlib.md5()
        with open(_p, "rb") as _f:
            for _b in iter(lambda: _f.read(1024 * 1024), b""):
                _h.update(_b)
        _md5 = _h.digest()

    async def _up_part(_idx):
        with open(_p, "rb") as _f:
            _f.seek(_idx * _chunk)
            _data = _f.read(_chunk)
        if not _data:
            return
        if _is_big:
            _req = _tl_functions.upload.SaveBigFilePartRequest(
                _file_id, _idx, _part_count, _data)
        else:
            _req = _tl_functions.upload.SaveFilePartRequest(
                _file_id, _idx, _data)
        _ok = await client(_req)
        if not _ok:
            raise RuntimeError(f"上传第 {_idx} 段失败")

    # 4 段一组并发传，避免一次开太多连接
    for _base in range(0, _part_count, PARALLEL_THREADS):
        _batch = [_up_part(i) for i in range(
            _base, min(_base + PARALLEL_THREADS, _part_count))]
        await asyncio.gather(*_batch)
    _res = (_tl_types.InputFileBig(_file_id, _part_count, _name) if _is_big
            else _tl_types.InputFile(_file_id, _part_count, _name, _md5))
    # 视频先把封面/属性生成好存起来：send_file 拿到 InputFile 后，
    # _file_to_media 拿不到本地路径，封面就生成不了，这里提前备好。
    try:
        if _telethon_is_video(_p):
            _thumb, _attrs = _video_thumb_attrs(_p)
            if _thumb or _attrs:
                _parallel_upload_attrs[_file_id] = (_thumb, _attrs)
    except Exception:
        pass
    return _res


def _is_photo_msg(m):
    if getattr(m, "photo", None) is not None:
        return True
    f = getattr(m, "file", None)
    return bool(f and (getattr(f, "mime_type", "") or "").startswith("image/"))


def _is_video_msg(m):
    if getattr(m, "video", None) is not None:
        return True
    f = getattr(m, "file", None)
    return bool(f and (getattr(f, "mime_type", "") or "").startswith("video/"))


def _media_kind(m):
    """媒体分类：photo / video / other，没媒体返回 None。"""
    if _is_photo_msg(m):
        return "photo"
    if _is_video_msg(m) or getattr(m, "gif", None) is not None:
        return "video"
    if getattr(m, "media", None):
        return "other"
    return None


def _count_media(msgs):
    """数一批消息里的媒体，返回 [图片, 视频, 其他]。"""
    c = [0, 0, 0]
    for m in msgs:
        k = _media_kind(m)
        if k == "photo":
            c[0] += 1
        elif k == "video":
            c[1] += 1
        elif k == "other":
            c[2] += 1
    return c


def _add_fail(failed, m):
    """失败计数：failed 是 [图片, 视频, 其他]，按消息的媒体类型加 1。"""
    k = _media_kind(m)
    if k == "photo":
        failed[0] += 1
    elif k == "video":
        failed[1] += 1
    elif k == "other":
        failed[2] += 1


def _counts_text(counts):
    """counts 是 [图片, 视频, 其他]，拼成“视频 X 个，图片 Y 张”，有其他再加“，其他 Z 个”。"""
    p, v, o = counts
    t = f"视频 {v} 个，图片 {p} 张"
    if o:
        t += f"，其他 {o} 个"
    return t


def pick_preview(intro, rest):
    """预览：4 张照片，不放视频。先按原帖顺序取总览里的照片，不足 4 张再从后面的内容里拿照片补；
    一张照片都没有就用 3 个视频；既没图也没视频就用第 1 条。"""
    photos = [m for m in intro if _is_photo_msg(m)]
    fill = [m for m in rest if _is_photo_msg(m)]
    out = (photos + fill)[:4]
    if out:
        return out
    pool = list(intro) + list(rest)
    videos = [m for m in pool if _is_video_msg(m)]
    if videos:
        return videos[:3]
    return pool[:1]


def preview_candidates(intro, rest):
    """预览候选：先按原帖顺序取总览里的照片，不足再从后面的内容里拿照片补，最多 15 个，
    下来按内容去重，凑够 4 张不一样的为止；一张照片都没有就用 3 个视频；既没图也没视频用第 1 条。"""
    photos = [m for m in intro if _is_photo_msg(m)]
    fill = [m for m in rest if _is_photo_msg(m)]
    out = (photos + fill)[:15]
    if out:
        return out
    pool = list(intro) + list(rest)
    videos = [m for m in pool if _is_video_msg(m)]
    if videos:
        return videos[:3]
    return pool[:1]


def file_md5(path):
    """文件内容的 md5，算不出来就返回 None。同一张图在频道里发两遍，
    文件 ID 不一样，但内容一样，md5 一样，靠这个去重。"""
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def check_disk(tmpdir, min_free_mb, need_mb=0):
    free = shutil.disk_usage(tmpdir).free / (1024 * 1024)
    if free - need_mb < min_free_mb:
        raise RuntimeError(f"磁盘剩余不足：剩余 {free:.0f}MB，需要预留 {min_free_mb}MB，已停止。")


class CancelledJob(Exception):
    """用户发 /cancel 取消了正在搬的任务。"""


async def _await_cancellable(coro, cancel_event):
    """跑一个下载/上传协程，0.5 秒查一次 cancel_event，取消了就中断它。
    没给 cancel_event 就直接跑。取消时抛 CancelledJob，不是 CancelledError，
    这样 worker 的 except 能正常回“已取消”，临时文件也能在 finally 里删掉。"""
    if cancel_event is None:
        return await coro
    task = asyncio.create_task(coro)
    try:
        while not task.done():
            if cancel_event.is_set():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                raise CancelledJob("已取消")
            await asyncio.sleep(0.5)
        return task.result()
    except asyncio.CancelledError:
        task.cancel()
        raise


# ---------- 流量限制 ----------

def traffic_mult(mode):
    return 2 if mode == "both" else 1


def _today_str():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def _month_str():
    return datetime.now(TZ).strftime("%Y-%m")


def period_start_for(today, reset_day):
    """按重置日算当前账期开始日。reset_day=1 就是自然月，=15 就是每月15号到下月14号。
    reset_day 只允许 1-28，避免 2 月没有 29/30/31 号的问题。"""
    reset_day = max(1, min(28, int(reset_day or 1)))
    if today.day >= reset_day:
        return today.replace(day=reset_day)
    if today.month == 1:
        return today.replace(year=today.year - 1, month=12, day=reset_day)
    return today.replace(month=today.month - 1, day=reset_day)


def next_reset_for(today, reset_day):
    """下次清零日。"""
    start = period_start_for(today, reset_day)
    if start.month == 12:
        return start.replace(year=start.year + 1, month=1)
    return start.replace(month=start.month + 1)


def load_traffic(path):
    """兼容旧版：返回 (month, used_bytes)。"""
    st = load_traffic_state(path)
    return st["month"], st["used"]


def load_traffic_state(path, reset_day=None):
    """读 traffic.json。到了设置的重置日就清零。返回 dict：
    {"month": "2026-11-01", "reset_day": 1, "used": int,
     "days": {"2026-11-27": {"bytes": int, "files": int}}, "last_report": "2026-11-26"}
    month 字段现在存的是账期开始日，不是自然月。"""
    now = datetime.now(TZ)
    today = now.date()
    stored_reset = 1
    stored = {}
    try:
        stored = json.loads(Path(path).read_text(encoding="utf-8"))
        stored_reset = int(stored.get("reset_day", 1) or 1)
    except (OSError, ValueError, TypeError):
        stored = {}
    if reset_day is not None:
        stored_reset = int(reset_day)
    stored_reset = max(1, min(28, stored_reset))
    period_start = period_start_for(today, stored_reset)
    period_key = period_start.strftime("%Y-%m-%d")
    if stored.get("month") == period_key or stored.get("period") == period_key:
        return {"month": period_key, "reset_day": stored_reset,
                "used": int(stored.get("used_bytes", 0)),
                "days": stored.get("days", {}) or {},
                "last_report": stored.get("last_report_date", "") or ""}
    return {"month": period_key, "reset_day": stored_reset,
            "used": 0, "days": {}, "last_report": stored.get("last_report_date", "") or ""}


def save_traffic(path, month, used_bytes):
    st = load_traffic_state(path)
    st["month"], st["used"] = month, int(used_bytes)
    save_traffic_state(path, st)


def save_traffic_state(path, state):
    try:
        Path(path).write_text(json.dumps({
            "month": state["month"], "period": state["month"],
            "reset_day": int(state.get("reset_day", 1)),
            "used_bytes": int(state["used"]),
            "days": state.get("days", {}),
            "last_report_date": state.get("last_report", "")}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass


def check_and_reserve_traffic(path, month, used_bytes, limit_gb, mode, size_bytes):
    """旧版入口（手动版用）：只记账期总量。"""
    st = {"month": month, "used": used_bytes, "days": {}, "last_report": "", "reset_day": 1}
    new_used = check_and_reserve_traffic_state(path, st, limit_gb, mode, size_bytes)
    return new_used


def check_and_reserve_traffic_state(path, state, limit_gb, mode, size_bytes):
    """下载前检查：本账期已用 + 这个文件（下载+上传）会不会超限。
    超了就抛错停下；没超就先把这份流量记上（账期总量 + 当日）并保存。"""
    if not limit_gb:
        return state["used"]
    need = int(size_bytes) * traffic_mult(mode)
    limit_bytes = int(limit_gb * 1024 * 1024 * 1024)
    if state["used"] + need > limit_bytes:
        raise RuntimeError(
            f"流量到限：本账期已用 {state['used'] / 1024**3:.2f}GB / 限额 {limit_gb}GB，"
            f"这个文件还要 {need / 1024**3:.2f}GB（文件 {size_bytes / 1024**3:.2f}GB x "
            f"{traffic_mult(mode)}），已停止。请等下个账期或调大 --traffic-limit-gb。")
    state["used"] += need
    day = _today_str()
    d = state.setdefault("days", {}).setdefault(day, {"bytes": 0, "files": 0})
    d["bytes"] += need
    d["files"] += 1
    save_traffic_state(path, state)
    return state["used"]


KOMARI_NET_FILE = "/opt/komari/net_static.json"


def server_traffic_gb(day_str):
    """Komari 探针记的服务器总流量（网卡 eth0，10 分钟一个采样），
    day_str 如 2026-11-28，返回那天收发合计多少 GB，拿不到就返回 None。"""
    try:
        with open(KOMARI_NET_FILE, encoding="utf-8") as f:
            d = json.load(f)
        samples = (d.get("interfaces") or {}).get("eth0") or []
        day = datetime.strptime(day_str, "%Y-%m-%d").date()
        tz = ZoneInfo("Asia/Shanghai")
        start = datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()
        end = start + 86400
        total = sum((s.get("rx", 0) + s.get("tx", 0))
                    for s in samples if start <= s.get("timestamp", 0) < end)
        if not total:
            return None
        return total / 1024 ** 3
    except Exception:
        return None


def daily_report_text(state, limit_gb, mode, day_str):
    """给某一天的日报文字。day_str 如 2026-11-26，一行一个数据。"""
    d = (state.get("days", {}) or {}).get(day_str, {"bytes": 0, "files": 0})
    used_gb = state["used"] / 1024**3
    server_gb = server_traffic_gb(day_str)
    lines = [f"昨日流量统计（{day_str}）",
             f"搬运：{d['bytes'] / 1024**3:.2f}GB",
             f"搬了：{d['files']} 个文件",
             f"服务器总流量：{server_gb:.2f}GB" if server_gb is not None else "服务器总流量：未知"]
    if limit_gb:
        lines.append(f"本账期累计：{used_gb:.2f}GB / {limit_gb}GB")
        lines.append(f"还剩：{limit_gb - used_gb:.2f}GB")
    else:
        lines.append(f"本账期累计：{used_gb:.2f}GB（不限额）")
    lines.append(f"（{mode}，x{traffic_mult(mode)}）")
    return "\n".join(lines)


async def _require_dest_discussion(client, dest_channel):
    """评论区要放进目标帖的讨论串：目标频道没绑讨论组就直接报清楚，别等发完预览帖才失败。
    查不到链接状态（网络问题）时不拦，后面拿讨论串那步再说。"""
    try:
        _full = await client(GetFullChannelRequest(await client.get_entity(dest_channel)))
    except Exception:
        return
    if not getattr(_full.full_chat, "linked_chat_id", None):
        raise ValueError("目标频道没绑讨论组，评论区放不进去：请先在频道设置里给目标频道绑一个讨论组，再重新搬")


async def _dest_discussion_root(client, dest_channel, dest_post_id):
    """拿目标帖的讨论串根。刚发完帖子讨论串可能还没建好，重试几次；最后拿不到就报清楚。"""
    await _require_dest_discussion(client, dest_channel)
    _last = None
    for _try in range(3):
        try:
            _disc = await client(GetDiscussionMessageRequest(
                peer=await client.get_entity(dest_channel), msg_id=dest_post_id))
            if _disc.messages:
                return _disc.messages[0]
        except Exception as e:
            _last = e
        await asyncio.sleep(3)
    raise ValueError("拿不到目标帖的讨论串，请确认目标频道已绑讨论组") from _last


async def copy_one(client, src_ref, src_post_id, dest_channel, tmpdir, limit=0,
                   max_file_mb=10240, max_cache_mb=10240, min_free_mb=500,
                   traffic_file="traffic.json", traffic_limit_gb=6000, traffic_mode="both",
                   traffic_state=None, on_progress=None, on_scanned=None, single_only=False,
                   only_ids=None):
    """搬一条帖子 + 它的评论串（如果有）。
    返回 (新帖ID, 源评论条数, 已搬组数, 预览数, 失败数)。
    失败数是 [图片, 视频, 其他]，只算下载不了、超上限被跳过的；
    评论区去重跳过的重复内容不算失败。
    扫完（帖子本身 + 评论区都找齐）后调 on_scanned(计划数)，计划数也是 [图片, 视频, 其他]。
    源帖没有评论串时也照样搬帖子本身，返回 (新帖ID, 0, 0, 0, 失败数)。
    single_only=True 时只搬转发的这一个，不展开相册，也不读评论区。
    only_ids=[...] 时只搬这些 ID（转发了相册其中几张时），不展开相册，也不读评论区。"""
    if traffic_state is None:
        traffic_state = load_traffic_state(traffic_file)
    src_entity = await client.get_entity(src_ref)
    src_post = await client.get_messages(src_entity, ids=src_post_id)
    if not src_post:
        raise ValueError(f"找不到源帖 {src_post_id}")

    # --- 只搬指定的几张（转发了相册其中一部分时） ---
    if only_ids:
        _only = []
        for _oid in only_ids:
            _m = await client.get_messages(src_entity, ids=_oid)
            if _m:
                _only.append(_m)
        if _only:
            src_group = sorted(_only, key=lambda x: x.id)
            print(f"只搬转发的 {len(src_group)} 张，不展开相册，不读评论区", flush=True)
            single_only = True
        else:
            src_group = [src_post]
    else:
        # --- 源帖本身可能是相册（多图一组）：把同 grouped_id 的都找出来一起搬 ---
        src_group = [src_post]
    src_gid = getattr(src_post, "grouped_id", None)
    if src_gid and not single_only and not only_ids:
        try:
            async for m in client.iter_messages(src_entity, min_id=src_post_id - 10,
                                               max_id=src_post_id + 10):
                if getattr(m, "grouped_id", None) == src_gid and m.id != src_post_id:
                    src_group.append(m)
            src_group.sort(key=lambda x: x.id)
        except Exception:
            src_group = [src_post]
    if len(src_group) > 1:
        print(f"源帖是相册，共 {len(src_group)} 张，一起搬", flush=True)
    if single_only and not only_ids:
        print("只搬勾选的这一个，不展开相册，不读评论区", flush=True)
    # 相册的评论串挂在第 1 张上：转的是第 2 张及以后时，也要按第 1 张的编号去找评论串
    # （只按触发的那张找会报无效，讨论组里那张的根消息下也没有回复）
    thread_post_id = src_group[0].id if src_group else src_post_id
    src_group_ids = {m.id for m in src_group}

    # --- 源评论串：有就读，没有也不报错，只搬帖子本身 ---
    comments = []
    has_comments = False
    adjacent_scan = False  # 方法5：后面紧挨着扫出来的内容，不是真正的评论串
    if single_only:
        print("单搬模式：跳过评论区扫描", flush=True)
    else:
        try:
            disc = await client(GetDiscussionMessageRequest(peer=src_entity, msg_id=thread_post_id))
            if disc.messages:
                src_root = disc.messages[0]
                print(f"源帖 {thread_post_id}，讨论串根 {src_root.id}，开始读评论……", flush=True)
                has_comments = True
                async for m in client.iter_messages(src_entity, reply_to=thread_post_id):
                    comments.append(m)
                    if limit and len(comments) >= limit:
                        break
                comments.reverse()
                print(f"源评论共 {len(comments)} 条", flush=True)
                # 讨论串是空的（0 条回复）：再试试后面紧挨着的内容，
                # 有些频道用 #话题 分组，总览帖后面跟着的图就是这套的内容
                if not comments:
                    try:
                        async for _m in client.iter_messages(src_entity, min_id=thread_post_id, max_id=thread_post_id + 500, reverse=True):
                            if _m.id in src_group_ids:
                                continue
                            _txt = raw_text_of(_m)
                            if "#" in _txt:
                                break
                            if _m.media:
                                comments.append(_m)
                                if limit and len(comments) >= limit:
                                    break
                        if comments:
                            adjacent_scan = True
                            print(f"讨论串是空的，扫后面紧挨着拿到源内容共 {len(comments)} 条", flush=True)
                        else:
                            print("讨论串是空的，后面也没有紧挨着的内容，只搬帖子本身", flush=True)
                            has_comments = False
                    except Exception as _e5:
                        print(f"扫后面紧挨着失败（{_e5}），只搬帖子本身", flush=True)
                        has_comments = False
            else:
                print("源帖没有评论串，只搬帖子本身", flush=True)
        except Exception as e:
            print(f"GetDiscussionMessage 失败（{e}），改用直接读回复试试……", flush=True)
            # 备用办法：直接按 reply_to 读评论，有些频道 GetDiscussionMessage 拿不到，但直接读回复能拿到
            try:
                async for m in client.iter_messages(src_entity, reply_to=thread_post_id):
                    comments.append(m)
                    if limit and len(comments) >= limit:
                        break
                if comments:
                    comments.reverse()
                    has_comments = True
                    print(f"直接读回复拿到源评论共 {len(comments)} 条", flush=True)
                else:
                    print("源帖没有评论串，只搬帖子本身", flush=True)
                    comments = []
                    has_comments = False
            except Exception as e2:
                print(f"直接读回复也失败（{e2}），改用讨论组找根消息试试……", flush=True)
                # 第三办法：拿频道的 linked 讨论组，在讨论组里找转发了这条主帖的根消息，再读它的回复
                try:
                    _full = await client(GetFullChannelRequest(src_entity))
                    _linked_id = getattr(_full.full_chat, "linked_chat_id", None)
                    if not _linked_id:
                        print("频道没绑讨论组，改用扫附近消息试试……", flush=True)
                        # 没绑讨论组时，回复可能就存在同一频道里，直接扫主帖后面 100 条
                        try:
                            async for _m in client.iter_messages(src_entity, min_id=thread_post_id, max_id=thread_post_id + 500):
                                _rt = getattr(_m, "reply_to_msg_id", None)
                                if _rt is None:
                                    _rh = getattr(_m, "reply_to", None)
                                    if _rh is not None:
                                        _rt = getattr(_rh, "reply_to_msg_id", None)
                                if _rt == thread_post_id:
                                    comments.append(_m)
                                    if limit and len(comments) >= limit:
                                        break
                            if comments:
                                comments.reverse()
                                has_comments = True
                                print(f"扫附近拿到源评论共 {len(comments)} 条", flush=True)
                            else:
                                print("没找到回复主帖的，改用扫后面紧挨着的内容试试……", flush=True)
                                try:
                                    async for _m in client.iter_messages(src_entity, min_id=thread_post_id, max_id=thread_post_id + 500, reverse=True):
                                        if _m.id in src_group_ids:
                                            continue
                                        _txt = raw_text_of(_m)
                                        if "#" in _txt:
                                            break
                                        if _m.media:
                                            comments.append(_m)
                                            if limit and len(comments) >= limit:
                                                break
                                    if comments:
                                        has_comments = True
                                        adjacent_scan = True
                                        print(f"扫后面紧挨着拿到源内容共 {len(comments)} 条", flush=True)
                                    else:
                                        print("源帖没有评论串，只搬帖子本身", flush=True)
                                        comments = []
                                        has_comments = False
                                except Exception as e5:
                                    print(f"源帖没有评论串（{e5}），只搬帖子本身", flush=True)
                                    comments = []
                                    has_comments = False
                        except Exception as e4:
                            print(f"源帖没有评论串（{e4}），只搬帖子本身", flush=True)
                            comments = []
                            has_comments = False
                    else:
                        _linked = await client.get_entity(PeerChannel(_linked_id))
                        _root = None
                        async for _m in client.iter_messages(_linked, limit=50):
                            _fwd = getattr(_m, "fwd_from", None)
                            if _fwd and getattr(_fwd, "channel_post", None) == thread_post_id:
                                _root = _m
                                break
                        if not _root:
                            print("源帖没有评论串（讨论组里没找到根消息），只搬帖子本身", flush=True)
                            comments = []
                            has_comments = False
                        else:
                            print(f"讨论组里找到根 {_root.id}，开始读评论……", flush=True)
                            async for m in client.iter_messages(_linked, reply_to=_root.id):
                                comments.append(m)
                                if limit and len(comments) >= limit:
                                    break
                            if comments:
                                comments.reverse()
                                has_comments = True
                                print(f"讨论组里拿到源评论共 {len(comments)} 条", flush=True)
                            else:
                                print("源帖没有评论串，只搬帖子本身", flush=True)
                                comments = []
                                has_comments = False
                except Exception as e3:
                    print(f"讨论组办法也失败（{e3}），改用扫附近消息试试……", flush=True)
                    # 第四办法：直接扫主帖后面 100 条，看哪些是回复主帖的（有些频道回复就存在同一频道里）
                    try:
                        async for _m in client.iter_messages(src_entity, min_id=thread_post_id, max_id=thread_post_id + 500):
                            _rt = getattr(_m, "reply_to_msg_id", None)
                            if _rt is None:
                                _rh = getattr(_m, "reply_to", None)
                                if _rh is not None:
                                    _rt = getattr(_rh, "reply_to_msg_id", None)
                            if _rt == thread_post_id:
                                comments.append(_m)
                                if limit and len(comments) >= limit:
                                    break
                        if comments:
                            comments.reverse()
                            has_comments = True
                            print(f"扫附近拿到源评论共 {len(comments)} 条", flush=True)
                        else:
                            print("没找到回复主帖的，改用扫后面紧挨着的内容试试……", flush=True)
                            # 第五办法：后面紧挨着的、只有图没话题的，当成这个总览的内容
                            # 遇到带 #话题 的就停，那是下一个总览
                            try:
                                async for _m in client.iter_messages(src_entity, min_id=thread_post_id, max_id=thread_post_id + 500, reverse=True):
                                    if _m.id in src_group_ids:
                                        continue
                                    _txt = raw_text_of(_m)
                                    if "#" in _txt:
                                        break
                                    if _m.media:
                                        comments.append(_m)
                                        if limit and len(comments) >= limit:
                                            break
                                if comments:
                                    has_comments = True
                                    adjacent_scan = True
                                    print(f"扫后面紧挨着拿到源内容共 {len(comments)} 条", flush=True)
                                else:
                                    print("源帖没有评论串，只搬帖子本身", flush=True)
                                    comments = []
                                    has_comments = False
                            except Exception as e5:
                                print(f"源帖没有评论串（{e5}），只搬帖子本身", flush=True)
                                comments = []
                                has_comments = False
                    except Exception as e4:
                        print(f"源帖没有评论串（{e4}），只搬帖子本身", flush=True)
                        comments = []
                        has_comments = False

    # 有评论要搬时目标频道必须绑讨论组：先检查，免得预览帖发出去了才失败
    if has_comments:
        await _require_dest_discussion(client, dest_channel)

    # --- 扫完了：报一下这次要搬多少视频、多少照片（帖子本身 + 评论区，按来源去重）---
    # 失败计数：下载不了、超上限被跳过的才算；评论区去重跳过的重复内容不算失败
    _failed = [0, 0, 0]  # 图片，视频，其他
    _plan_msgs = []
    _seen_ids = set()
    for _m in ([m for m in src_group if getattr(m, "media", None)]
               + [m for m in comments if getattr(m, "media", None)]):
        if _m.id not in _seen_ids:
            _seen_ids.add(_m.id)
            _plan_msgs.append(_m)
    _planned = _count_media(_plan_msgs)
    if on_scanned:
        try:
            await on_scanned(tuple(_planned))
        except Exception as _e:
            print(f"扫完提示发不出去（{_e}），继续搬", flush=True)

    # 目标频道发新帖（重新下载再上传，不带转发来源）
    # 第 2 种：标题里一个字下面藏着链接、加粗等，用原 entities 原样搬
    # 第 3 种：图片下面的 inline 按钮，只搬 URL 按钮
    src_entities = extract_entities(src_group[0])
    src_buttons = extract_buttons(src_group[0])

    # --- 有真实评论串也走 4 张照片预览模式：新帖是预览帖（总览照片按原帖顺序，不足 4 张拿评论区照片补），
    # 评论区只搬评论区原本的全部内容，和预览重复的也照搬；
    # 总览媒体里没进预览的多余部分，放评论区开头，不会丢 ---
    preview_dest_post = None
    preview_count = 0
    preview_hashes = set()
    intro_leftover = []
    album_overflow = False
    if not adjacent_scan and has_comments:
        _pool = [m for m in src_group if getattr(m, "media", None)] + list(comments)
        if any(getattr(m, "media", None) for m in _pool):
            _preview_cands = preview_candidates(
                [m for m in src_group if getattr(m, "media", None)], list(comments))
            _files = []
            _kept_ids = set()
            for m in _preview_cands:
                if len(_files) >= 4:
                    break
                if m.id in _kept_ids:
                    continue
                if max_file_mb and msg_file_size_mb(m) > max_file_mb:
                    raise ValueError(f"源帖文件 {msg_file_size_mb(m):.0f}MB 超过上限 {max_file_mb}MB，已跳过")
                # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
                if getattr(m, "file", None) is None:
                    print(f"  跳过无文件媒体（消息 {m.id}）", flush=True)
                    continue
                traffic_state["used"] = check_and_reserve_traffic_state(
                    traffic_file, traffic_state,
                    traffic_limit_gb, traffic_mode, int(m.file.size or 0))
                check_disk(tmpdir, min_free_mb, msg_file_size_mb(m))
                p = await _dl_media(client, m, tmpdir)
                if p:
                    _h = file_md5(p)
                    if _h is not None and _h in preview_hashes:
                        print(f"  预览跳过重复图片（消息 {m.id}，内容和前面一张一样）", flush=True)
                        try:
                            Path(p).unlink()
                        except Exception:
                            pass
                        continue
                    if _h is not None:
                        preview_hashes.add(_h)
                    _files.append(p)
                    _kept_ids.add(m.id)
                else:
                    _add_fail(_failed, m)
            preview_count = len(_files)
            print(f"真实评论串共 {len(comments)} 条，预览用 {preview_count} 个（已去重）", flush=True)
            if not _files:
                raise ValueError("源帖没有能下载的文件")
            try:
                # 预览帖的文字取相册第 1 张（标题都在第 1 张上），转的是第 2 张及以后时它自己没文字
                _preview_cap = raw_text_of(src_group[0]) or raw_text_of(src_post) or None
                if len(_files) == 1:
                    preview_dest_post = await _send_file(
                        client, dest_channel, _files[0], caption=_preview_cap,
                        entities=src_entities, buttons=src_buttons, what="发新帖（预览）")
                else:
                    r = await _send_file(
                        client, dest_channel, _files, caption=_preview_cap,
                        entities=src_entities, buttons=src_buttons, what="发新帖（预览）")
                    preview_dest_post = r[0] if isinstance(r, list) else r
            finally:
                delete_files(_files)
            print(f"预览帖已发：{preview_dest_post.id}", flush=True)
            intro_leftover = [m for m in src_group
                              if getattr(m, "media", None) and m.id not in _kept_ids]
    if adjacent_scan and comments:
        # 总数 = 总览本身带媒体（有的话）+ 后面紧挨着的内容；总览纯文字时就是 comments 的条数
        pool = [m for m in src_group if getattr(m, "media", None)] + list(comments)
        total_items = len(pool)
        _cap_text = raw_text_of(src_post)
        _cap_ents = src_entities
        if not _cap_text.strip() and pool:
            _cap_text = raw_text_of(pool[0])
        _cap_text = _cap_text.strip() or None
        if total_items <= 10:
            print(f"相邻内容共 {total_items} 条（≤10），直接搬一组，不放评论区", flush=True)
            _files = []
            for m in pool:
                if max_file_mb and msg_file_size_mb(m) > max_file_mb:
                    raise ValueError(f"源帖文件 {msg_file_size_mb(m):.0f}MB 超过上限 {max_file_mb}MB，已跳过")
                # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
                if getattr(m, "file", None) is None:
                    print(f"  跳过无文件媒体（消息 {m.id}）", flush=True)
                    continue
                traffic_state["used"] = check_and_reserve_traffic_state(
                    traffic_file, traffic_state,
                    traffic_limit_gb, traffic_mode, int(m.file.size or 0))
                check_disk(tmpdir, min_free_mb, msg_file_size_mb(m))
                p = await _dl_media(client, m, tmpdir)
                if p:
                    _files.append(p)
                else:
                    _add_fail(_failed, m)
            if not _files:
                raise ValueError("源帖没有能下载的文件")
            try:
                if len(_files) == 1:
                    preview_dest_post = await _send_file(
                        client, dest_channel, _files[0], caption=_cap_text,
                        entities=_cap_ents, buttons=src_buttons, what="发新帖")
                else:
                    r = await _send_file(
                        client, dest_channel, _files, caption=_cap_text,
                        entities=_cap_ents, buttons=src_buttons, what="发新帖")
                    preview_dest_post = r[0] if isinstance(r, list) else r
            finally:
                delete_files(_files)
            print(f"目标新帖已发（直接搬一组）：{preview_dest_post.id}", flush=True)
            return preview_dest_post.id, 0, 0, 0, tuple(_failed)
        # >10：先发预览帖（总览照片按原帖顺序，不足 4 张拿相邻内容里的照片补），
        # 再把后面紧挨着的全部内容搬进评论区（和预览重复的也照搬，评论区就是原本的那些内容）
        _preview_cands = preview_candidates(
            [m for m in src_group if getattr(m, "media", None)], list(comments))
        _files = []
        for m in _preview_cands:
            if len(_files) >= 4:
                break
            if max_file_mb and msg_file_size_mb(m) > max_file_mb:
                raise ValueError(f"源帖文件 {msg_file_size_mb(m):.0f}MB 超过上限 {max_file_mb}MB，已跳过")
            # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
            if getattr(m, "file", None) is None:
                print(f"  跳过无文件媒体（消息 {m.id}）", flush=True)
                continue
            traffic_state["used"] = check_and_reserve_traffic_state(
                traffic_file, traffic_state,
                traffic_limit_gb, traffic_mode, int(m.file.size or 0))
            check_disk(tmpdir, min_free_mb, msg_file_size_mb(m))
            p = await _dl_media(client, m, tmpdir)
            if p:
                _h = file_md5(p)
                if _h is not None and _h in preview_hashes:
                    print(f"  预览跳过重复图片（消息 {m.id}，内容和前面一张一样）", flush=True)
                    try:
                        Path(p).unlink()
                    except Exception:
                        pass
                    continue
                if _h is not None:
                    preview_hashes.add(_h)
                _files.append(p)
            else:
                _add_fail(_failed, m)
        preview_count = len(_files)
        print(f"相邻内容共 {total_items} 条（>10），预览用 {preview_count} 个（已去重），评论区再搬全部相邻内容", flush=True)
        if not _files:
            raise ValueError("源帖没有能下载的文件")
        try:
            if len(_files) == 1:
                preview_dest_post = await _send_file(
                    client, dest_channel, _files[0], caption=_cap_text,
                    entities=_cap_ents, buttons=src_buttons, what="发新帖（预览）")
            else:
                r = await _send_file(
                    client, dest_channel, _files, caption=_cap_text,
                    entities=_cap_ents, buttons=src_buttons, what="发新帖（预览）")
                preview_dest_post = r[0] if isinstance(r, list) else r
        finally:
            delete_files(_files)
        print(f"预览帖已发：{preview_dest_post.id}", flush=True)
        # 评论区就是扫出来的相邻内容本身（不含总览），和预览重复的也照搬；不把预览整体再搬一次
    if not has_comments and not adjacent_scan and preview_dest_post is None:
        # 相册溢出：没有真实评论串、也不是相邻内容，但东西多（>=10），也走预览+评论模式，
        # 评论区放全部内容（含预览那几张），这样老相册重发也能整理成一帖一串；
        # 不到 10 个就直接走下面的一组直发，不拆预览
        _src_media = [m for m in src_group if getattr(m, "media", None)]
        if len(_src_media) >= 10:
            album_overflow = True
            await _require_dest_discussion(client, dest_channel)
            _preview_cands = preview_candidates(_src_media, [])
            _files = []
            _kept_ids = set()
            for m in _preview_cands:
                if len(_files) >= 4:
                    break
                if m.id in _kept_ids:
                    continue
                if max_file_mb and msg_file_size_mb(m) > max_file_mb:
                    raise ValueError(f"源帖文件 {msg_file_size_mb(m):.0f}MB 超过上限 {max_file_mb}MB，已跳过")
                # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
                if getattr(m, "file", None) is None:
                    print(f"  跳过无文件媒体（消息 {m.id}）", flush=True)
                    continue
                traffic_state["used"] = check_and_reserve_traffic_state(
                    traffic_file, traffic_state,
                    traffic_limit_gb, traffic_mode, int(m.file.size or 0))
                check_disk(tmpdir, min_free_mb, msg_file_size_mb(m))
                p = await _dl_media(client, m, tmpdir)
                if p:
                    _h = file_md5(p)
                    if _h is not None and _h in preview_hashes:
                        print(f"  预览跳过重复图片（消息 {m.id}，内容和前面一张一样）", flush=True)
                        try:
                            Path(p).unlink()
                        except Exception:
                            pass
                        continue
                    if _h is not None:
                        preview_hashes.add(_h)
                    _files.append(p)
                    _kept_ids.add(m.id)
                else:
                    _add_fail(_failed, m)
            preview_count = len(_files)
            print(f"相册溢出共 {len(_src_media)} 条（>=10），预览用 {preview_count} 个（已去重），评论区再搬全部", flush=True)
            if not _files:
                raise ValueError("源帖没有能下载的文件")
            try:
                _preview_cap = raw_text_of(src_group[0]) or raw_text_of(src_post) or None
                if len(_files) == 1:
                    preview_dest_post = await _send_file(
                        client, dest_channel, _files[0], caption=_preview_cap,
                        entities=src_entities, buttons=src_buttons, what="发新帖（预览）")
                else:
                    r = await _send_file(
                        client, dest_channel, _files, caption=_preview_cap,
                        entities=src_entities, buttons=src_buttons, what="发新帖（预览）")
                    preview_dest_post = r[0] if isinstance(r, list) else r
            finally:
                delete_files(_files)
            print(f"预览帖已发：{preview_dest_post.id}", flush=True)
            # 评论区放全部内容（含预览那几张），总览多余部分不再单独放开头
            comments = list(_src_media)
            has_comments = True
            intro_leftover = []
    if preview_dest_post is not None:
        dest_post = preview_dest_post
    elif src_post.media:
        src_files = []
        caption = raw_text_of(src_group[0]) or None
        for m in src_group:
            if not m.media:
                continue
            if max_file_mb and msg_file_size_mb(m) > max_file_mb:
                raise ValueError(f"源帖文件 {msg_file_size_mb(m):.0f}MB 超过上限 {max_file_mb}MB，已跳过")
            # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
            if getattr(m, "file", None) is None:
                print(f"  跳过无文件媒体（消息 {m.id}）", flush=True)
                continue
            traffic_state["used"] = check_and_reserve_traffic_state(
                traffic_file, traffic_state,
                traffic_limit_gb, traffic_mode, int(m.file.size or 0))
            check_disk(tmpdir, min_free_mb, msg_file_size_mb(m))
            p = await _dl_media(client, m, tmpdir)
            if p:
                src_files.append(p)
            else:
                _add_fail(_failed, m)
        if not src_files:
            raise ValueError("源帖没有能下载的文件")
        try:
            if len(src_files) == 1:
                dest_post = await _send_file(
                    client, dest_channel, src_files[0], caption=caption,
                    entities=src_entities, buttons=src_buttons, what="发新帖")
            else:
                # 相册：最多 10 张一批，超了拆批（第一批带标题）
                dest_post = None
                for batch_no, batch in enumerate(chunks(src_files, 10), 1):
                    cap = caption if batch_no == 1 else None
                    # 标题、链接、按钮只在第一批带，后面的批不带
                    cap_ents = src_entities if batch_no == 1 else None
                    cap_btns = src_buttons if batch_no == 1 else None
                    batch_mb = sum(Path(p).stat().st_size for p in batch if Path(p).exists()) / (1024 * 1024)
                    if batch_mb > max_cache_mb and len(batch) > 1:
                        for single in batch:
                            r = await _send_file(
                                client, dest_channel, single, caption=cap,
                                entities=cap_ents, buttons=cap_btns, what="发新帖单张")
                            cap = None
                            cap_ents = None
                            cap_btns = None
                            if dest_post is None:
                                dest_post = r
                    else:
                        r = await _send_file(
                            client, dest_channel, batch, caption=cap,
                            entities=cap_ents, buttons=cap_btns, what="发新帖")
                        if dest_post is None:
                            # send_file 传列表时返回的是 list，取第一条当新帖 ID
                            dest_post = r[0] if isinstance(r, list) else r
        finally:
            delete_files(src_files)
    else:
        _txt = raw_text_of(src_post) or "(无文字)"
        _ents = src_entities
        dest_post = await _send_message(
            client, dest_channel, _txt, entities=_ents,
            buttons=src_buttons, what="发新帖")
    print(f"目标新帖已发：{dest_post.id}", flush=True)

    # 没有评论串就到此为止：新帖在目标频道里会自动带一个空评论区（只要目标频道绑了讨论组）
    if not has_comments:
        return dest_post.id, 0, 0, 0, tuple(_failed)

    await asyncio.sleep(2)
    dest_root = await _dest_discussion_root(client, dest_channel, dest_post.id)
    print(f"目标讨论串根：{dest_root.id}", flush=True)

    # 总览图里没进预览的多余部分，先放评论区开头（不带标题，标题已经在预览帖上了）
    done = 0
    if intro_leftover:
        _lf_files = []
        for m in intro_leftover:
            if max_file_mb and msg_file_size_mb(m) > max_file_mb:
                print(f"  跳过超大文件：{msg_file_size_mb(m):.0f}MB > {max_file_mb}MB（消息 {m.id}）", flush=True)
                _add_fail(_failed, m)
                continue
            # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
            if getattr(m, "file", None) is None:
                print(f"  跳过无文件媒体（消息 {m.id}）", flush=True)
                continue
            traffic_state["used"] = check_and_reserve_traffic_state(
                traffic_file, traffic_state,
                traffic_limit_gb, traffic_mode, int(m.file.size or 0))
            check_disk(tmpdir, min_free_mb, msg_file_size_mb(m))
            p = await _dl_media(client, m, tmpdir)
            if p:
                _h = file_md5(p)
                if _h is not None and _h in preview_hashes:
                    print(f"  评论跳过预览图（消息 {m.id}，内容和预览里那张一样）", flush=True)
                    try:
                        Path(p).unlink()
                    except Exception:
                        pass
                    continue
                _lf_files.append(p)
            else:
                _add_fail(_failed, m)
        if _lf_files:
            for batch in chunks(_lf_files, 10):
                try:
                    await _send_file(
                        client, dest_channel, batch if len(batch) > 1 else batch[0],
                        caption=None, entities=None, comment_to=dest_post.id,
                        what="总览多余图进评论区")
                finally:
                    delete_files(batch)
                await asyncio.sleep(1)
            done += 1
            print(f"  总览多余图已放评论区开头（{len(intro_leftover)} 张）", flush=True)

    # 评论区统一重排：照片先发、每 10 个一组，照片发完另起一组发视频、每 10 个一组；
    # 动图归视频，其他文件最后单独成组；每组只带组里第一张带文字的标题
    _media = [m for m in comments if getattr(m, "media", None)]
    _n_text_only = len(comments) - len(_media)
    if _n_text_only:
        print(f"  跳过纯文字评论 {_n_text_only} 条", flush=True)
    _photos = [m for m in _media if getattr(m, "photo", None)]
    _videos = [m for m in _media if not getattr(m, "photo", None)
               and (getattr(m, "video", None) or getattr(m, "gif", None))]
    _others = [m for m in _media if not getattr(m, "photo", None)
               and not getattr(m, "video", None) and not getattr(m, "gif", None)]
    _kinds = [("照片", _photos), ("视频", _videos), ("其他", _others)]
    _total_chunks = sum((len(v) + 9) // 10 for _, v in _kinds if v)
    _chunk_no = 0
    _sent_items = 0
    _comment_hashes = set()  # 评论区内容去重：同一次搬运里发过同样内容的就跳过（和预览无关）
    if on_progress:
        on_progress(f"评论区：共 {len(_media)} 条，正在搬…")
    for _kind, _items in _kinds:
        if not _items:
            continue
        for _chunk in chunks(_items, 10):
            _chunk_no += 1
            pairs = []
            skipped = 0
            for m in _chunk:
                if max_file_mb and msg_file_size_mb(m) > max_file_mb:
                    print(f"  跳过超大文件：{msg_file_size_mb(m):.0f}MB > {max_file_mb}MB（消息 {m.id}）", flush=True)
                    skipped += 1
                    _add_fail(_failed, m)
                    continue
                # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
                if getattr(m, "file", None) is None:
                    print(f"  跳过无文件媒体（消息 {m.id}）", flush=True)
                    continue
                traffic_state["used"] = check_and_reserve_traffic_state(
                    traffic_file, traffic_state,
                    traffic_limit_gb, traffic_mode, int(m.file.size or 0))
                check_disk(tmpdir, min_free_mb, msg_file_size_mb(m))
                p = await _dl_media(client, m, tmpdir)
                if p:
                    _h = file_md5(p)
                    if _h is not None and _h in _comment_hashes:
                        print(f"  评论跳过重复内容（消息 {m.id}，和前面发过的一样）", flush=True)
                        try:
                            Path(p).unlink()
                        except Exception:
                            pass
                        continue
                    if _h is not None:
                        _comment_hashes.add(_h)
                    pairs.append((m, p))
                else:
                    _add_fail(_failed, m)
            if not pairs:
                continue
            files = [p for _, p in pairs]
            # 标题：这组里第一张留下来且带文字的，配文保留；
            # 相册溢出时标题清掉，评论区只放媒体，不跟预览帖重复
            _cap_m = next((m for m, _ in pairs if (raw_text_of(m) or "").strip()), None)
            caption = raw_text_of(_cap_m) if _cap_m else None
            cap_ents = extract_entities(_cap_m) if _cap_m else None
            if album_overflow:
                caption = None
                cap_ents = None
            for batch_no, batch in enumerate(chunks(files, 10), 1):
                batch_mb = sum(Path(p).stat().st_size for p in batch if Path(p).exists()) / (1024 * 1024)
                try:
                    if batch_mb > max_cache_mb and len(batch) > 1:
                        cap = caption
                        cap_e = cap_ents
                        for single in batch:
                            await _send_file(
                                client, dest_channel, single, caption=cap,
                                entities=cap_e, comment_to=dest_post.id,
                                what=f"媒体评论 {_kind} 单张")
                            cap = None
                            cap_e = None
                            delete_files([single])
                            await asyncio.sleep(1)
                    else:
                        await _send_file(
                            client, dest_channel, batch,
                            caption=caption if batch_no == 1 else None,
                            entities=cap_ents if batch_no == 1 else None,
                            comment_to=dest_post.id,
                            what=f"媒体评论 {_kind} 第 {batch_no} 批")
                except Exception as e:
                    # 整组发失败（比如其中一张 Telegram 不认，Media invalid）：
                    # 改成一张一张发，坏的那张跳过记失败，好的照常发，别让一张坏文件毁了整组
                    print(f"  [{_kind} 第 {batch_no} 批] 整组发失败（{e}），改单张发", flush=True)
                    _cap = caption if batch_no == 1 else None
                    _cap_e = cap_ents if batch_no == 1 else None
                    _p2m = {p: m for m, p in pairs}
                    for _single in batch:
                        if not Path(_single).exists():
                            continue
                        try:
                            await _send_file(
                                client, dest_channel, _single,
                                caption=_cap, entities=_cap_e, comment_to=dest_post.id,
                                what=f"媒体评论 {_kind} 单张（补发）")
                            _cap = None
                            _cap_e = None
                        except Exception as e2:
                            _m = _p2m.get(_single)
                            print(f"  跳过坏文件（消息 {_m.id if _m else '?'}，{e2}）", flush=True)
                            if _m is not None:
                                _add_fail(_failed, _m)
                        finally:
                            delete_files([_single])
                        await asyncio.sleep(1)
                    print(f"  [{_kind} {_chunk_no}/{_total_chunks}] 媒体评论已发（单张补发）", flush=True)
                    continue
                finally:
                    delete_files(batch)
                print(f"  [{_kind} {_chunk_no}/{_total_chunks}] 媒体评论已发（{len(batch)} 张）", flush=True)
                await asyncio.sleep(1)
            _sent_items += len(files)
            if on_progress:
                on_progress(f"评论区：第 {_chunk_no}/{_total_chunks} 组，已发 {_sent_items}/{len(_media)} 条")
            done += 1
    return dest_post.id, len(comments), done, preview_count, tuple(_failed)


async def main():
    ap = argparse.ArgumentParser(description="转发帖子给这个号，自动搬运带评论区的帖子")
    ap.add_argument("--dest-channel", default=os.environ.get("TG_DEST_CHANNEL", ""),
                    help="目标频道，如 @my_channel 或 -100...。可以不给，启动后在收藏夹发 /set_dest @新频道 来设")
    ap.add_argument("--master-id", type=int, default=int(os.environ.get("TG_MASTER_ID", "0") or 0),
                    help="有小号时填：只有这个用户 ID 发来的转发才会触发（就是你主号的数字 ID）；"
                         "用 --self-mode 时不用填，默认就是登录的这个号自己")
    ap.add_argument("--self-mode", action="store_true",
                    help="没小号时用：用登录的这个主号自己跑，监听自己的收藏夹，"
                         "把帖子转发到收藏夹就触发，不用填 --master-id")
    ap.add_argument("--api-id", type=int, default=int(os.environ.get("TG_API_ID", "0") or 0))
    ap.add_argument("--api-hash", default=os.environ.get("TG_API_HASH", ""))
    ap.add_argument("--phone", default=os.environ.get("TG_PHONE", ""),
                    help="手机号，带 +86，如 +86138xxxxxxx。不填就运行时问你")
    ap.add_argument("--force-sms", action="store_true",
                    help="默认强制走应用内消息（777000），不走短信。加这个才强制走短信")
    ap.add_argument("--bot-token", default=os.environ.get("TG_BOT_TOKEN", ""),
                    help="Bot Token（BotFather 建的真 Bot）。给了就开启 Bot 触发：把帖子转发给这个 Bot 就开始搬，转发到 Bot 会带来源，第三方转发到收藏夹不带来源时用这个")
    ap.add_argument("--bot-session", default="bot_listener",
                    help="Bot 的 session 文件名，默认 bot_listener")
    ap.add_argument("--session", default="copy_listener")
    ap.add_argument("--limit", type=int, default=0, help="每条只搬前 N 条评论，0 = 全部")
    ap.add_argument("--max-file-mb", type=int, default=10240, help="单个文件超过这个 MB 就跳过，默认 10240（10G）")
    ap.add_argument("--max-cache-mb", type=int, default=10240, help="一批缓存总大小超过这个 MB 就改一张一张发，默认 10240（10G）")
    ap.add_argument("--min-free-mb", type=int, default=500, help="磁盘剩余小于这个 MB 就停，默认 500")
    ap.add_argument("--traffic-limit-gb", type=float, default=None, help="每月流量限额 GB，不填就用 settings.json 里存的（没有就默认 6000，0 = 不限）")
    ap.add_argument("--traffic-mode", choices=["both", "out"], default="both",
                    help="both=双向计费按文件大小x2，out=只算出站按x1，默认 both")
    ap.add_argument("--traffic-file", default="traffic.json", help="流量用量记录文件，默认 traffic.json")
    ap.add_argument("--traffic-reset-day", type=int, default=None, help="每月几号清零流量，1-28，默认 1（每月1号）。不填就用 traffic.json 里上次存的")
    ap.add_argument("--daily-report-hour", type=int, default=8, help="每天几点（北京时间）自动推昨日流量统计，默认 8，0 = 不推")
    args = ap.parse_args()

    traffic_state = load_traffic_state(args.traffic_file, reset_day=args.traffic_reset_day)
    # 命令行传了重置日就存下来，之后 /set_traffic_day 和重启都记得住
    if args.traffic_reset_day is not None:
        save_traffic_state(args.traffic_file, traffic_state)

    if not args.api_id or not args.api_hash:
        print("缺 api_id / api_hash", file=sys.stderr)
        sys.exit(2)
    # 全部可改设置：先读 settings.json 里存的，再用启动参数覆盖（启动参数只在第一次有用，之后以 Bot 菜单改的为准）
    _saved_settings = load_settings()
    settings_holder = {
        "traffic_limit_gb": float(_saved_settings.get("traffic_limit_gb", args.traffic_limit_gb or 6000)),
        "traffic_mode": _saved_settings.get("traffic_mode", args.traffic_mode or "both"),
        "max_file_mb": int(_saved_settings.get("max_file_mb", args.max_file_mb or 10240)),
        "max_cache_mb": int(_saved_settings.get("max_cache_mb", args.max_cache_mb or 10240)),
        "min_free_mb": int(_saved_settings.get("min_free_mb", args.min_free_mb or 500)),
        "daily_report_hour": int(_saved_settings.get("daily_report_hour", args.daily_report_hour if args.daily_report_hour is not None else 8)),
        "bound_channels": list(_saved_settings.get("bound_channels", []) or []),
        "sync_channels": list(_saved_settings.get("sync_channels", []) or []),
        "sync_delay_hours": int(_saved_settings.get("sync_delay_hours", 12)),
        "sync_idle_minutes": int(_saved_settings.get("sync_idle_minutes", 5)),
    }
    # 启动参数如果和默认值不一样，说明这次是特意传的，存下来
    if args.traffic_limit_gb:
        settings_holder["traffic_limit_gb"] = float(args.traffic_limit_gb)
    if args.traffic_mode:
        settings_holder["traffic_mode"] = args.traffic_mode
    save_settings(settings_holder)
    if settings_holder["traffic_limit_gb"]:
        _nxt = next_reset_for(datetime.now(TZ).date(), traffic_state["reset_day"])
        print(f"流量：本账期 {traffic_state['month']} 起已用 {traffic_state['used'] / 1024**3:.2f}GB / "
              f"限额 {settings_holder['traffic_limit_gb']}GB（{settings_holder['traffic_mode']}，x{traffic_mult(settings_holder['traffic_mode'])}），"
              f"每月 {traffic_state['reset_day']} 号清零，下次 {_nxt}，"
              f"每日 {settings_holder['daily_report_hour']} 点自动推昨日统计", flush=True)
    dest_arg = (args.dest_channel or "").strip()
    if dest_arg:
        dest_channel = parse_dest(dest_arg)
        save_dest_to_file(dest_channel)
    else:
        saved = load_dest_from_file()
        if saved:
            dest_channel = parse_dest(saved)
        else:
            # 第一次也可以不给，启动后在收藏夹发 /set_dest 来设
            dest_channel = None
            print("还没设目标频道：启动后在收藏夹发 /set_dest @新频道 来设，设好再转发。", flush=True)
    if not args.self_mode and not args.master_id:
        print("缺 --master-id，或改用 --self-mode（没小号时用主号+收藏夹）", file=sys.stderr)
        sys.exit(2)
    # 用一个可变的 holder 存目标频道，/set_dest 改的就是它，worker 每次搬运都读最新的
    dest_holder = {"channel": dest_channel}

    client = TelegramClient(args.session, args.api_id, args.api_hash)
    _install_video_thumb_hook(client)  # 发视频时自动补封面和真实时长/宽高（需服务器装 ffmpeg）
    await client.connect()
    if not await client.is_user_authorized():
        # 手动发码，强制走应用内消息（777000），不走短信
        phone = (args.phone or "").strip() or input("手机号 (+86...): ").strip()
        sent = await client.send_code_request(phone, force_sms=args.force_sms)
        _t = type(sent.type).__name__ if getattr(sent, "type", None) else "应用内消息"
        if args.force_sms:
            print(f"验证码已强制发短信，请看短信：{_t}", flush=True)
        else:
            print(f"验证码已发到应用内消息，请打开手机 Telegram 看 777000 的消息：{_t}", flush=True)
        code = input("请输入验证码: ").strip()
        try:
            await client.sign_in(phone, code)
        except SessionPasswordNeededError:
            pwd = input("请输入两步验证密码: ").strip()
            await client.sign_in(password=pwd)
    me = await client.get_me()
    master_id = me.id if args.self_mode else args.master_id
    _dest_txt = dest_holder["channel"] if dest_holder["channel"] else "还没设，在收藏夹发 /set_dest @新频道"
    print(f"监听号已登录：{me.id}，目标频道：{_dest_txt}，只认：{master_id}"
          f"{'（主号+收藏夹模式）' if args.self_mode else ''}", flush=True)
    if args.self_mode:
        print("用法：把喜欢的频道帖子转发到自己的“收藏夹”就行，不用发链接。", flush=True)
    else:
        print("用法：把喜欢的频道帖子转发给这个号，或把帖子链接发给它。", flush=True)
    print("设频道：在 Telegram 里发 /set_dest @新频道 即可，不用上服务器。", flush=True)

    # Bot 触发（第 2 种）：给了 --bot-token 就再起一个 Bot 客户端
    # 用户把帖子转发给这个 Bot，Bot 收到带来源的转发就入队，真正搬运还是用上面的用户号
    bot_client = None
    bot_me = None
    if (args.bot_token or "").strip():
        bot_client = TelegramClient(args.bot_session, args.api_id, args.api_hash)
        await bot_client.start(bot_token=args.bot_token.strip())
        bot_me = await bot_client.get_me()
        print(f"Bot 已登录：@{getattr(bot_me, 'username', '')}（{bot_me.id}），把帖子转发给这个 Bot 就开始搬。", flush=True)
        print("Bot 里也能发命令：/set_dest @新频道、/dest、/traffic、/today、/help", flush=True)
        # Bot 菜单命令：让用户在 Bot 里打 / 就能看到命令列表
        try:
            await bot_client(_tl_functions.bots.SetBotCommandsRequest(
                scope=_tl_types.BotCommandScopeDefault(),
                lang_code="",
                commands=[
                    _tl_types.BotCommand(command="start", description="打开菜单"),
                    _tl_types.BotCommand(command="progress", description="看搬运进度"),
                    _tl_types.BotCommand(command="dest", description="看当前目标频道"),
                    _tl_types.BotCommand(command="set_dest", description="设目标频道"),
                    _tl_types.BotCommand(command="today", description="看今天流量"),
                    _tl_types.BotCommand(command="traffic", description="看流量"),
                    _tl_types.BotCommand(command="cancel", description="取消搬运"),
                    _tl_types.BotCommand(command="help", description="帮助"),
                ]))
            print("Bot 菜单命令已注册", flush=True)
        except Exception as e:
            print(f"Bot 菜单命令注册失败（{e}），不影响搬运", flush=True)

    queue = asyncio.Queue()
    recent = {}  # (频道, 帖ID) -> 时间戳，去重：同一条 5 分钟内只搬一次
    recent_groups = {}  # (频道, grouped_id) -> 搬完的时间戳，去重：同一套相册搬完后 5 分钟内只搬一次
    cancel_event = asyncio.Event()  # /cancel 发出后置位，正在搬的任务在下一个检查点 / 下载上传中中断
    job_state = {"running": False, "desc": "", "progress": "", "job_id": None}  # 当前正在搬的任务，供 /cancel 和 /进度 判断
    job_seq = {"n": 0}  # 任务编号，递增：段2 上的“取消这个搬运”按钮靠它认准是哪一个任务
    cancel_kind = {"kind": "all"}  # 这次取消是“全部”(/cancel)还是“只停这一个”(段2 按钮)

    def _progress_text():
        """给 /进度 和菜单“进度”按钮用的同一句进度。"""
        if not job_state.get("running"):
            return "现在没有在搬的。"
        _p = job_state.get("progress") or "刚开始，还没有进度。"
        if job_state.get("kind") == "append":
            return f"正在追加：{job_state.get('desc', '')}\n{_p}"
        return f"正在搬：{job_state.get('desc', '')}\n{_p}"

    async def worker():
        while True:
            _item = await queue.get()
            event, src_ref, src_post_id, _jid = _item[0], _item[1], _item[2], _item[3]
            # 第 5 个是“是不是转发来的”，第 6 个是“只搬这几个 ID”（转发了相册其中几张时），
            # 第 7 个是“搬到哪个频道”（同步任务带的本源目标，手动搬运没有这一项）
            _is_forward = _item[4] if len(_item) > 4 else True
            _only_ids = _item[5] if len(_item) > 5 else None
            _dest_override = _item[6] if len(_item) > 6 else None
            tmpdir = Path(tempfile.mkdtemp(prefix="copy_listener_"))
            job_state["running"] = True
            job_state["kind"] = "copy"
            job_state["job_id"] = _jid
            if src_ref == "direct_batch":
                # src_post_id 是 (items, mode)，直接拼会把一整串对象地址打出来：只写个数
                try:
                    _n = len(src_post_id[0]) if isinstance(src_post_id, tuple) else len(src_post_id)
                except Exception:
                    _n = 0
                job_state["desc"] = f"无来源批量 {_n} 个"
            else:
                job_state["desc"] = f"{src_ref}/{src_post_id}"
            job_state["progress"] = "刚开始，正在搬帖子本身…"
            try:
                # 同步任务带了本源目标就用它，否则用当前全局目标
                dest_now = _dest_override or dest_holder["channel"]
                if not dest_now:
                    await event.reply("还没设目标频道，先发 /set_dest @新频道 来设，设好再转发这条。")
                    continue
                # 回给用户的消息里写频道名，不写 -100... 数字：先在已绑定里找名字，找不到就现查
                _dest_name = str(dest_now)
                try:
                    for _c in (settings_holder.get("bound_channels", []) or []):
                        if str(_c.get("id")) == str(dest_now):
                            _dest_name = _c.get("title") or str(dest_now)
                            break
                    else:
                        _ent = await client.get_entity(parse_dest(str(dest_now)))
                        _dest_name = getattr(_ent, "title", None) or getattr(_ent, "username", None) or str(dest_now)
                except Exception:
                    _dest_name = str(dest_now)
                # 无来源批量搬：src_post_id 是一批 (event, message)，
                # ≤10 直接搬成一组，>10 先发预览帖（按原帖顺序取前 4 张照片），评论区再搬全部内容
                if src_ref == "direct_batch":
                    # src_post_id 是 (items, mode)，mode: normal=直接搬，preview=预览+评论，auto=≤10直接、>10预览
                    if isinstance(src_post_id, tuple) and len(src_post_id) == 2:
                        _items, _mode = list(src_post_id[0] or []), src_post_id[1] or "auto"
                    else:
                        _items, _mode = list(src_post_id or []), "auto"
                    if not _items:
                        continue
                    _msgs = sorted([_m for _e, _m in _items], key=lambda m: m.id)
                    _dl = {_m.id: (_e.client or client) for _e, _m in _items}
                    total = len(_msgs)
                    _b_planned = _count_media(_msgs)
                    _b_failed = [0, 0, 0]  # 图片，视频，其他：下载不了、超上限被跳过的才算
                    _cap_text = ""
                    _cap_ents = None
                    _cap_btns = None
                    for _m in _msgs:
                        if raw_text_of(_m).strip():
                            _cap_text = raw_text_of(_m).strip()
                            _cap_ents = extract_entities(_m)
                            _cap_btns = extract_buttons(_m)
                            break
                    _cap_text = _cap_text or None
                    _do_preview = (_mode == "preview") or (_mode == "auto" and total > 10)
                    if not _do_preview:
                        # 正常转发：直接搬成一组（>10 就拆成每 10 个一组，分开发），不放评论区
                        print(f"无来源批量共 {total} 个，正常转发，直接搬", flush=True)
                        await event.reply(f"收到，开始搬\n搬到：{_dest_name}\n批量：{total} 个\n方式：正常转发")
                        await event.reply(f"本次搬运：{_counts_text(_b_planned)}",
                                          buttons=[[Button.inline("❌ 取消这个搬运", f"cancel_job:{_jid}".encode())]])
                        dest_id = None
                        _posts = 0
                        _total_groups = (total + 9) // 10
                        for _chunk in chunks(_msgs, 10):
                            if cancel_event.is_set():
                                raise CancelledJob("已取消")
                            _paths = []
                            for _m in _chunk:
                                if settings_holder["max_file_mb"] and msg_file_size_mb(_m) > settings_holder["max_file_mb"]:
                                    print(f"  跳过超大文件：{msg_file_size_mb(_m):.0f}MB > {settings_holder['max_file_mb']}MB（消息 {_m.id}）", flush=True)
                                    _add_fail(_b_failed, _m)
                                    continue
                                # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
                                if getattr(_m, "file", None) is None:
                                    print(f"  跳过无文件媒体（消息 {_m.id}）", flush=True)
                                    continue
                                traffic_state["used"] = check_and_reserve_traffic_state(
                                    args.traffic_file, traffic_state,
                                    settings_holder["traffic_limit_gb"], settings_holder["traffic_mode"], int(_m.file.size or 0))
                                check_disk(tmpdir, settings_holder["min_free_mb"], msg_file_size_mb(_m))
                                _p = await _await_cancellable(_dl_media(_dl[_m.id], _m, str(tmpdir / _dl_name(_m))), cancel_event)
                                if _p:
                                    _paths.append(_p)
                                else:
                                    _add_fail(_b_failed, _m)
                            if not _paths:
                                continue
                            try:
                                _cap = _cap_text if _posts == 0 else None
                                _ce = _cap_ents if _posts == 0 else None
                                _cb = _cap_btns if _posts == 0 else None
                                if len(_paths) == 1:
                                    sent = await _send_file(
                                        client, dest_now, _paths[0], caption=_cap,
                                        entities=_ce, buttons=_cb, what="发新帖")
                                else:
                                    sent = await _send_file(
                                        client, dest_now, _paths, caption=_cap,
                                        entities=_ce, buttons=_cb, what="发新帖")
                                if dest_id is None:
                                    dest_id = sent.id if hasattr(sent, "id") else sent[0].id
                                _posts += 1
                                job_state["progress"] = f"正常转发：第 {_posts}/{_total_groups} 组（共 {total} 个）"
                            except Exception as e:
                                # 整组发失败（比如其中一张 Telegram 不认，Media invalid）：
                                # 改成一张一张发，坏的那张跳过记失败，好的照常发，别让一张坏文件毁了整组
                                print(f"  [正常转发第 {_posts + 1} 组] 整组发失败（{e}），改单张发", flush=True)
                                _cap = _cap_text if _posts == 0 else None
                                _ce = _cap_ents if _posts == 0 else None
                                _cb = _cap_btns if _posts == 0 else None
                                _sent_any = False
                                for _i, _single in enumerate(_paths):
                                    if not Path(_single).exists():
                                        continue
                                    try:
                                        _s = await _send_file(
                                            client, dest_now, _single, caption=_cap,
                                            entities=_ce, buttons=_cb, what="发新帖（单张补发）")
                                        if dest_id is None:
                                            dest_id = _s.id if hasattr(_s, "id") else _s[0].id
                                        _sent_any = True
                                        _cap = None
                                        _ce = None
                                        _cb = None
                                    except Exception as e2:
                                        _m = _chunk[_i] if _i < len(_chunk) else None
                                        print(f"  跳过坏文件（消息 {_m.id if _m else '?'}，{e2}）", flush=True)
                                        if _m is not None:
                                            _add_fail(_b_failed, _m)
                                    finally:
                                        delete_files([_single])
                                    await asyncio.sleep(1)
                                if _sent_any:
                                    _posts += 1
                                    job_state["progress"] = f"正常转发：第 {_posts}/{_total_groups} 组（共 {total} 个）"
                                continue
                            finally:
                                delete_files(_paths)
                            await asyncio.sleep(1)
                        if dest_id is None:
                            await event.reply("搬失败了：这些文件下载不了。")
                            continue
                        await event.reply(f"搬完了\n搬到：{_dest_name}（{dest_id}）\n批量：{total} 个\n分组：{_posts} 组\n评论区：无")
                        if any(_b_failed):
                            await event.reply(f"失败：{_counts_text(_b_failed)}")
                        continue
                    # 预览+评论：先发预览帖（按原帖顺序取前 4 张不一样的照片），再把剩下的搬进评论区（选 2 时不管几个都走这里）
                    _preview_cands = preview_candidates(list(_msgs), [])
                    _preview_hashes = set()
                    _files = []
                    for _m in _preview_cands:
                        if len(_files) >= 4:
                            break
                        if settings_holder["max_file_mb"] and msg_file_size_mb(_m) > settings_holder["max_file_mb"]:
                            print(f"  跳过超大文件：{msg_file_size_mb(_m):.0f}MB > {settings_holder['max_file_mb']}MB（消息 {_m.id}）", flush=True)
                            _add_fail(_b_failed, _m)
                            continue
                        # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
                        if getattr(_m, "file", None) is None:
                            print(f"  跳过无文件媒体（消息 {_m.id}）", flush=True)
                            continue
                        traffic_state["used"] = check_and_reserve_traffic_state(
                            args.traffic_file, traffic_state,
                            settings_holder["traffic_limit_gb"], settings_holder["traffic_mode"], int(_m.file.size or 0))
                        check_disk(tmpdir, settings_holder["min_free_mb"], msg_file_size_mb(_m))
                        _p = await _await_cancellable(_dl_media(_dl[_m.id], _m, str(tmpdir / _dl_name(_m))), cancel_event)
                        if _p:
                            _h = file_md5(_p)
                            if _h is not None and _h in _preview_hashes:
                                print(f"  预览跳过重复图片（消息 {_m.id}，内容和前面一张一样）", flush=True)
                                try:
                                    Path(_p).unlink()
                                except Exception:
                                    pass
                                continue
                            if _h is not None:
                                _preview_hashes.add(_h)
                            _files.append(_p)
                        else:
                            _add_fail(_b_failed, _m)
                    preview = _files
                    print(f"无来源批量共 {total} 个，预览用 {len(preview)} 个（已去重），评论区再搬全部内容", flush=True)
                    await event.reply(f"收到，开始搬\n搬到：{_dest_name}\n批量：{total} 个\n预览：{len(preview)} 个")
                    await event.reply(f"本次搬运：{_counts_text(_b_planned)}",
                                      buttons=[[Button.inline("❌ 取消这个搬运", f"cancel_job:{_jid}".encode())]])
                    if not _files:
                        await event.reply("搬失败了：预览文件下载不了。")
                        continue
                    # 预览+评论要把内容放进目标帖的讨论串：先检查频道绑没绑讨论组，免得预览帖发出去了才失败
                    await _require_dest_discussion(client, dest_now)
                    try:
                        if len(_files) == 1:
                            dest_post = await _send_file(
                                client, dest_now, _files[0], caption=_cap_text,
                                entities=_cap_ents, buttons=_cap_btns, what="发新帖（预览）")
                        else:
                            r = await _send_file(
                                client, dest_now, _files, caption=_cap_text,
                                entities=_cap_ents, buttons=_cap_btns, what="发新帖（预览）")
                            dest_post = r[0] if isinstance(r, list) else r
                    finally:
                        delete_files(_files)
                    print(f"预览帖已发：{dest_post.id}", flush=True)
                    await asyncio.sleep(2)
                    dest_root = await _dest_discussion_root(client, dest_now, dest_post.id)
                    print(f"目标讨论串根：{dest_root.id}", flush=True)
                    groups = group_comments(_msgs)
                    done = 0
                    comment_sent = 0
                    for gi, group in enumerate(groups, 1):
                        if cancel_event.is_set():
                            raise CancelledJob("已取消")
                        files, caption = [], raw_text_of(group[0]) or None
                        cap_ents = extract_entities(group[0])
                        for m in group:
                            if not m.media:
                                continue
                            if settings_holder["max_file_mb"] and msg_file_size_mb(m) > settings_holder["max_file_mb"]:
                                print(f"  跳过超大文件：{msg_file_size_mb(m):.0f}MB > {settings_holder['max_file_mb']}MB（消息 {m.id}）", flush=True)
                                _add_fail(_b_failed, m)
                                continue
                            # 有媒体但没有可下载的文件（比如投票、网页预览），跳过，别让它把整个搬运弄崩
                            if getattr(m, "file", None) is None:
                                print(f"  跳过无文件媒体（消息 {m.id}）", flush=True)
                                continue
                            traffic_state["used"] = check_and_reserve_traffic_state(
                                args.traffic_file, traffic_state,
                                settings_holder["traffic_limit_gb"], settings_holder["traffic_mode"], int(m.file.size or 0))
                            check_disk(tmpdir, settings_holder["min_free_mb"], msg_file_size_mb(m))
                            p = await _await_cancellable(_dl_media(_dl[m.id], m, tmpdir), cancel_event)
                            if p:
                                files.append(p)
                            else:
                                _add_fail(_b_failed, m)
                        if not files:
                            continue
                        for batch_no, batch in enumerate(chunks(files, 10), 1):
                            batch_mb = sum(Path(p).stat().st_size for p in batch if Path(p).exists()) / (1024 * 1024)
                            try:
                                if batch_mb > settings_holder["max_cache_mb"] and len(batch) > 1:
                                    cap = caption
                                    cap_e = cap_ents
                                    for single in batch:
                                        await _send_file(
                                            client, dest_now, single, caption=cap,
                                            entities=cap_e, comment_to=dest_post.id,
                                            what=f"媒体评论 {gi} 单张")
                                        cap = None
                                        cap_e = None
                                        delete_files([single])
                                        await asyncio.sleep(1)
                                else:
                                    await _send_file(
                                        client, dest_now, batch,
                                        caption=caption if batch_no == 1 else None,
                                        entities=cap_ents if batch_no == 1 else None,
                                        comment_to=dest_post.id,
                                        what=f"媒体评论 {gi} 第 {batch_no} 批")
                            except Exception as e:
                                # 整组发失败（比如其中一张 Telegram 不认，Media invalid）：
                                # 改成一张一张发，坏的那张跳过记失败，好的照常发
                                print(f"  [媒体评论 {gi} 第 {batch_no} 批] 整组发失败（{e}），改单张发", flush=True)
                                _cap = caption if batch_no == 1 else None
                                _cap_e = cap_ents if batch_no == 1 else None
                                for _single in batch:
                                    if not Path(_single).exists():
                                        continue
                                    try:
                                        await _send_file(
                                            client, dest_now, _single,
                                            caption=_cap, entities=_cap_e,
                                            comment_to=dest_post.id,
                                            what=f"媒体评论 {gi} 单张（补发）")
                                        _cap = None
                                        _cap_e = None
                                    except Exception as e2:
                                        print(f"  跳过坏文件（{e2}）", flush=True)
                                    finally:
                                        delete_files([_single])
                                    await asyncio.sleep(1)
                                print(f"  [{gi}/{len(groups)}] 媒体评论已发（单张补发）", flush=True)
                                continue
                            finally:
                                delete_files(batch)
                            print(f"  [{gi}/{len(groups)}] 媒体评论已发（{len(batch)} 张）", flush=True)
                            await asyncio.sleep(1)
                        comment_sent += len(files)
                        done += 1
                        job_state["progress"] = f"评论区：第 {done}/{len(groups)} 组，共 {comment_sent}/{total} 条"
                    await event.reply(f"搬完了\n搬到：{_dest_name}（{dest_post.id}）\n批量：{total} 个\n预览：{len(preview)} 个\n评论区：{done} 组（共 {comment_sent} 条）")
                    if any(_b_failed):
                        await event.reply(f"失败：{_counts_text(_b_failed)}")
                    continue
                # 无来源直接搬：Bot 收到的文件本身，没有原频道，不知道评论串，只能搬本身
                if src_ref == "direct":
                    msg = event.message
                    dl_client = event.client or client
                    # 一组多个内容：等 2 秒让同一组的消息都到齐，再一起搬成一组相册
                    _gid = getattr(msg, "grouped_id", None)
                    _msgs = [msg]
                    if _gid:
                        await asyncio.sleep(2)
                        try:
                            _ids = list(range(max(1, msg.id - 10), msg.id + 11))
                            _all = await dl_client.get_messages(event.chat_id, ids=_ids)
                            _tmp = [m for m in (_all or []) if m and getattr(m, "grouped_id", None) == _gid and getattr(m, "media", None)]
                            if len(_tmp) > 1:
                                _msgs = sorted(_tmp, key=lambda m: m.id)
                        except Exception:
                            _msgs = [msg]
                    await event.reply(f"收到，开始搬\n搬到：{_dest_name}\n批量：{len(_msgs)} 个")
                    _paths = []
                    _cap = ""
                    _entities = []
                    _buttons = []
                    _total_sz = 0
                    for _m in _msgs:
                        _p = await _dl_media(dl_client, _m, str(tmpdir / _dl_name(_m)))
                        if not _p:
                            continue
                        _paths.append(_p)
                        _total_sz += Path(_p).stat().st_size
                        if raw_text_of(_m):
                            _cap = raw_text_of(_m)
                            _entities = extract_entities(_m)
                            _buttons = extract_buttons(_m)
                    if not _paths:
                        await event.reply("搬失败了：这个文件下载不了。")
                        continue
                    # 流量也记一下（下载+上传 x2 或 x1）
                    try:
                        traffic_state["used"] = check_and_reserve_traffic_state(
                            args.traffic_file, traffic_state,
                            settings_holder["traffic_limit_gb"], settings_holder["traffic_mode"], int(_total_sz))
                    except Exception as _e:
                        await event.reply(f"搬失败了：{_e}")
                        continue
                    if len(_paths) == 1:
                        sent = await _send_file(
                            client, dest_now, _paths[0], caption=_cap or None,
                            entities=_entities, buttons=_buttons, what="发新帖")
                    else:
                        sent = await _send_file(
                            client, dest_now, _paths, caption=_cap or None,
                            entities=_entities, buttons=_buttons, what="发新帖")
                    dest_id = sent.id if hasattr(sent, "id") else sent[0].id
                    await event.reply(f"搬完了\n搬到：{_dest_name}（{dest_id}）\n批量：{len(_msgs)} 个\n评论区：无")
                    continue
                # 相册去重：转相册时每张图会单独来一条，帖子 ID 不同但 grouped_id 相同，
                # 只搬第一条，后面同套图的直接跳过（搬完后 5 分钟内有效）。
                # 注意：时间戳必须记在搬完那一刻，不能记在开始搬那一刻——
                # 一套大相册（111 条评论）要搬几十分钟，记开始时间的话，
                # 第二条来检查时 300 秒早就过了，等于没去重（3290/3295、3300/3305 都是这么漏的）。
                _gid = None
                for _try in range(3):
                    try:
                        _src_msg = await client.get_messages(src_ref, ids=src_post_id)
                        _gid = getattr(_src_msg, "grouped_id", None) if _src_msg else None
                        break
                    except Exception:
                        if _try < 2:
                            await asyncio.sleep(2)
                if _gid is None:
                    print(f"  警告：查不到 {src_ref}/{src_post_id} 的 grouped_id，相册去重跳过（可能重复搬）", flush=True)
                _gkey = (str(src_ref), _gid) if _gid else None
                # 只搬其中几张时不按整套去重（转的是不同的几张，不算重复）；整套才按 grouped_id 去重
                if _gkey and not _only_ids:
                    _now = time.time()
                    if _gkey in recent_groups and _now - recent_groups[_gkey] < 300:
                        await event.reply("这套相册 5 分钟内已经搬过，跳过。")
                        continue
                if cancel_event.is_set():
                    raise CancelledJob("已取消")
                # 只搬转发的几张时（_only_ids 不为空）：不展开相册、不读评论区；
                # 整套或单帖时 _only_ids 为空，走正常逻辑
                _single_only = bool(_only_ids)
                await event.reply(f"收到，开始搬\n搬到：{_dest_name}")
                async def _on_scanned(_planned):
                    await event.reply(f"扫完了\n本次搬运：{_counts_text(_planned)}",
                                      buttons=[[Button.inline("❌ 取消这个搬运", f"cancel_job:{_jid}".encode())]])

                dest_id, total, done, preview_count, _failed = await _await_cancellable(copy_one(
                    client, src_ref, src_post_id, dest_now, tmpdir, limit=args.limit,
                    max_file_mb=settings_holder["max_file_mb"], max_cache_mb=settings_holder["max_cache_mb"],
                    min_free_mb=settings_holder["min_free_mb"],
                    traffic_file=args.traffic_file, traffic_limit_gb=settings_holder["traffic_limit_gb"],
                    traffic_mode=settings_holder["traffic_mode"], traffic_state=traffic_state,
                    on_progress=lambda t: job_state.update(progress=t),
                    on_scanned=_on_scanned, single_only=_single_only, only_ids=_only_ids), cancel_event)
                if total == 0:
                    await event.reply(f"搬完了\n搬到：{_dest_name}（{dest_id}）\n评论区：无")
                elif preview_count:
                    await event.reply(f"搬完了\n搬到：{_dest_name}（{dest_id}）\n预览：{preview_count} 个\n源评论：{total} 条\n评论区：{done} 组")
                else:
                    await event.reply(f"搬完了\n搬到：{_dest_name}（{dest_id}）\n源评论：{total} 条\n评论区：{done} 组")
                if any(_failed):
                    await event.reply(f"失败：{_counts_text(_failed)}")
                # 搬完了才记时间：下一条同套相册来检查时，300 秒从这里算；
                # 只搬其中几张时不记（不影响整套去重）
                if _gkey and not _only_ids:
                    recent_groups[_gkey] = time.time()
            except CancelledJob:
                print(f"搬运已取消 {src_ref}/{src_post_id}", flush=True)
                try:
                    if cancel_kind.get("kind") == "one":
                        await event.reply("已取消：这条没搬完，已停，排队的还在。")
                    else:
                        await event.reply("已取消：这条没搬完，已停，排队的也清了。")
                except Exception:
                    pass
            except Exception as e:
                print(f"搬运失败 {src_ref}/{src_post_id}：{e}", flush=True)
                try:
                    await event.reply(f"搬失败了：{e}")
                except Exception:
                    pass
            finally:
                job_state["running"] = False
                job_state["kind"] = None
                job_state["desc"] = ""
                job_state["progress"] = ""
                job_state["job_id"] = None
                cancel_kind["kind"] = "all"
                if cancel_event.is_set():
                    cancel_event.clear()
                shutil.rmtree(tmpdir, ignore_errors=True)
                queue.task_done()

    asyncio.create_task(worker())

    async def daily_report_loop():
        """每天早上 8 点（北京时间）推昨日流量统计到收藏夹/主号私聊。
        启动时如果昨天已过 8 点还没推过，就先补推一次，避免重启漏推。"""
        target = me.id if args.self_mode else master_id
        while True:
            try:
                _hour = int(settings_holder.get("daily_report_hour", 8) or 0)
                if not _hour:
                    await asyncio.sleep(3600)
                    continue
                now = datetime.now(TZ)
                # 昨天的日期
                yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
                # 今天 8 点
                today_report = now.replace(hour=_hour, minute=0, second=0, microsecond=0)
                if now >= today_report and traffic_state.get("last_report") != yesterday:
                    # 到了今天 8 点还没推昨天，就推
                    text = daily_report_text(traffic_state, settings_holder["traffic_limit_gb"], settings_holder["traffic_mode"], yesterday)
                    # 只往 Bot 里推，不往收藏夹里推了
                    if bot_client is not None:
                        await bot_client.send_message(master_id, text)
                    else:
                        await client.send_message(target, text)
                    traffic_state["last_report"] = yesterday
                    save_traffic_state(args.traffic_file, traffic_state)
                    print(f"已推昨日流量统计：{yesterday}", flush=True)
                # 算下一次 8 点
                nxt = today_report if now < today_report else today_report + timedelta(days=1)
                await asyncio.sleep(max(60, (nxt - datetime.now(TZ)).total_seconds()))
            except Exception as e:
                print(f"日报推送出错：{e}，60 秒后重试", flush=True)
                await asyncio.sleep(60)

    asyncio.create_task(daily_report_loop())

    # --- 无来源批量：一次转多个时，Telegram 不带总数，改成跳选项让用户点 ---
    # 单张：等 3 秒没新消息就直接搬，不跳选项；多张：跳出 1 正常转发 / 2 预览+评论，
    # 点一下就按那批已收到的全部处理，不用回数字；180 秒不点就按正常转发搬。
    direct_state = {"items": [], "task": None, "asking": False,
                    "choice": None, "options_msg": None, "last_arrival": 0.0, "asked_at": 0.0}

    # --- 转发相册缓冲：转相册时 Telegram 一张一张发过来，等 2 秒收齐再判断 ---
    # 收齐的数量 = 相册总数 → 转的是整套，直接搬整套（带评论区），不问；
    # 收齐的数量 < 相册总数 → 只转了其中几张，只搬转发的这几张，不带评论区，也不问。
    forward_buffer = {}  # grouped_id -> {"items": [(event, src_ref, src_post_id)], "last_arrival": float, "task": Task|None}

    async def flush_forward_buffer(gid):
        """等 2 秒没新转发后，把同一 grouped_id 收齐的转发拿去入队。"""
        try:
            while True:
                await asyncio.sleep(0.5)
                _buf = forward_buffer.get(gid)
                if not _buf or not _buf["items"]:
                    return
                if time.time() - _buf["last_arrival"] >= 2.0:
                    break
            _buf = forward_buffer.pop(gid, None)
            if not _buf or not _buf["items"]:
                return
            _items = _buf["items"]
            _first_event, _src_ref, _first_id = _items[0]
            # 数一下这套相册一共几张
            _album_n = 0
            try:
                async for _m in client.iter_messages(_src_ref, min_id=_first_id - 10,
                                                    max_id=_first_id + 10):
                    if getattr(_m, "grouped_id", None) == gid and getattr(_m, "media", None):
                        _album_n += 1
            except Exception:
                _album_n = 0
            _got = len({i[2] for i in _items})
            if _album_n and _got >= _album_n:
                print(f"转发相册收齐 {_got}/{_album_n} 张，是整套，直接搬整套", flush=True)
                job_seq["n"] += 1
                await queue.put((_first_event, _src_ref, _first_id, job_seq["n"], True, None))
            else:
                _ids = sorted({i[2] for i in _items})
                print(f"转发相册只收齐 {_got} 张（相册共 {_album_n} 张），只搬转发的这几张", flush=True)
                job_seq["n"] += 1
                await queue.put((_first_event, _src_ref, _first_id, job_seq["n"], True, _ids))
            print(f"已入队：{_src_ref} / {_first_id}，队列 {queue.qsize()} 条", flush=True)
        finally:
            _b = forward_buffer.get(gid)
            if _b:
                _b["task"] = None

    # --- 同步频道：源频道有新帖子就自动搬，隔 12 小时 ---
    # 流程：新帖子先收进 sync_buffer，等 sync_idle_minutes（默认 5 分钟）没新帖子，
    # 算一波发完了，按第一条的发布时间 + sync_delay_hours（默认 12 小时）排进 sync_pending；
    # 调度器每分钟检查，到时间的入队搬运（走正常搬运逻辑，预览+评论规则照旧）。
    # last_id 只有入队搬运后才往前推，漏掉的由定时补扫捞回来；重启丢的待搬批次，
    # 补扫会按 last_id 重新收进来再排，不会丢。
    class _SyncEvent:
        """同步任务用的 event：reply 发到主号的 Bot 私聊，搬运进度照常通知。"""
        def __init__(self):
            pass
        async def reply(self, text, buttons=None):
            if bot_client is None:
                return
            try:
                await bot_client.send_message(master_id, text, buttons=buttons)
            except Exception:
                pass

    sync_buffer = {}  # key -> {"items": [msg], "last_arrival": float, "task": Task|None, "src": cid, "first_date": datetime}
    sync_pending = []  # [{"src": cid, "ids": [msg_id...], "first_date": datetime, "due": float}]
    sync_seen = set()  # (src_id, msg_id)：已收进缓冲或待搬队列的，补扫和新帖都不要重复收
    _sync_event = _SyncEvent()

    def _sync_dest_name(dest_id):
        """同步目标频道的名字：先在已绑定里找，找不到就显示编号。"""
        if not dest_id:
            return "还没设"
        for _c in (settings_holder.get("bound_channels", []) or []):
            if str(_c.get("id")) == str(dest_id):
                return _c.get("title") or str(dest_id)
        return str(dest_id)

    def _sync_advance_last(src_id, max_id):
        s = settings_holder.get("sync_channels", []) or []
        for c in s:
            if str(c.get("id")) == str(src_id):
                if int(c.get("last_id") or 0) < int(max_id):
                    c["last_id"] = int(max_id)
                    persist_settings()
                break

    def _sync_buffer_add(msg, src_id):
        _key_id = (str(src_id), int(msg.id))
        if _key_id in sync_seen:
            return
        sync_seen.add(_key_id)
        _gid = getattr(msg, "grouped_id", None)
        _key = _gid if _gid else f"single:{msg.id}"
        _buf = sync_buffer.get(_key)
        if _buf is None:
            _buf = sync_buffer[_key] = {"items": [], "last_arrival": time.time(), "task": None,
                                        "src": src_id, "first_date": getattr(msg, "date", None)}
            _buf["task"] = asyncio.create_task(flush_sync_buffer(_key))
        if all(m.id != msg.id for m in _buf["items"]):
            _buf["items"].append(msg)
        _buf["last_arrival"] = time.time()

    async def flush_sync_buffer(key):
        """等 sync_idle_minutes 没新帖子，算一波发完了，按第一条发布时间 + 12 小时排队。"""
        try:
            _idle = float(settings_holder.get("sync_idle_minutes", 5)) * 60.0
            while True:
                await asyncio.sleep(5)
                _buf = sync_buffer.get(key)
                if not _buf or not _buf["items"]:
                    return
                if time.time() - _buf["last_arrival"] >= _idle:
                    break
            _buf = sync_buffer.pop(key, None)
            if not _buf or not _buf["items"]:
                return
            _items = sorted(_buf["items"], key=lambda m: m.id)
            _ids = [m.id for m in _items]
            _first = _buf.get("first_date") or _items[0].date
            _delay = float(settings_holder.get("sync_delay_hours", 12)) * 3600.0
            _due = _first.timestamp() + _delay if _first is not None else time.time()
            if _due < time.time():
                _due = time.time()
            sync_pending.append({"src": _buf["src"], "ids": _ids, "first_date": _first, "due": _due})
            print(f"同步：源 {_buf['src']} 收齐 {len(_ids)} 条，排到 {_due} 搬", flush=True)
        finally:
            _b = sync_buffer.get(key)
            if _b:
                _b["task"] = None

    async def sync_scheduler_loop():
        """每分钟检查一次，到时间的同步批次入队搬运。"""
        while True:
            try:
                await asyncio.sleep(60)
                _now = time.time()
                _due_items = [p for p in sync_pending if p["due"] <= _now]
                for _p in _due_items:
                    sync_pending.remove(_p)
                    # 每个同步源有自己的目标频道；没设的用当前全局目标
                    _src_rec = next((c for c in (settings_holder.get("sync_channels", []) or [])
                                     if str(c.get("id")) == str(_p["src"])), None)
                    _dest = (_src_rec or {}).get("dest") or dest_holder.get("channel")
                    if not _dest:
                        print("同步：没设目标频道，这批先放回排队", flush=True)
                        sync_pending.append(_p)
                        continue
                    _ids = _p["ids"]
                    job_seq["n"] += 1
                    await queue.put((_sync_event, _p["src"], _ids[0], job_seq["n"], True, _ids, str(_dest)))
                    _sync_advance_last(_p["src"], max(_ids))
                    for _id in _ids:
                        sync_seen.discard((str(_p["src"]), int(_id)))
                    print(f"同步已入队：{_p['src']} / {_ids[0]}～{_ids[-1]} 共 {len(_ids)} 条 → {_dest}，队列 {queue.qsize()} 条", flush=True)
            except asyncio.CancelledError:
                return
            except Exception as e:
                print(f"同步调度出错：{e}", flush=True)

    async def sync_catchup_loop():
        """每 10 分钟补扫一次：源频道里编号大于 last_id 的帖子，漏掉的捞回来。"""
        while True:
            try:
                await asyncio.sleep(600)
                _sync = list(settings_holder.get("sync_channels", []) or [])
                for _c in _sync:
                    _cid = _c.get("id")
                    _last = int(_c.get("last_id") or 0)
                    try:
                        _ent = await client.get_entity(parse_dest(str(_cid)))
                        _new = []
                        async for _m in client.iter_messages(_ent, min_id=_last, reverse=True, limit=100):
                            if _m.id <= _last:
                                continue
                            if getattr(_m, "action", None) is not None:
                                continue
                            if not getattr(_m, "media", None) and not (getattr(_m, "text", None) or "").strip():
                                continue
                            _new.append(_m)
                        for _m in _new:
                            _sync_buffer_add(_m, _cid)
                        if _new:
                            print(f"同步补扫：{_cid} 捞回 {len(_new)} 条", flush=True)
                    except Exception as e:
                        print(f"同步补扫 {_cid} 出错：{e}", flush=True)
            except asyncio.CancelledError:
                return
            except Exception as e:
                print(f"同步补扫出错：{e}", flush=True)

    asyncio.create_task(sync_scheduler_loop())
    asyncio.create_task(sync_catchup_loop())

    # --- 追加到评论区：发自己频道帖子的链接，再发文件，就把文件追加到那个帖子的评论区 ---
    # 用户已不再搬自己频道的内容，所以自己频道链接 = 直接追加，不用再问。
    # 去重靠 Telegram 文件指纹（photo/document id），不用下载评论区内容就能比对。
    append_state = {"target": None, "until": 0, "items": [],
                    "last_arrival": 0, "task": None, "flush_task": None, "event": None,
                    "comment_fetched": set(), "range_pending": None, "range_task": None}

    def _append_clear(cancel_flush=True):
        """退出追加模式。cancel_flush 为 True 时也停掉正在跑的追加冲刷任务。"""
        _ft = append_state.get("flush_task")
        if cancel_flush and _ft is not None and not _ft.done():
            _ft.cancel()
        _t = append_state.get("task")
        if _t is not None and not _t.done():
            _t.cancel()
        _rt = append_state.get("range_task")
        if _rt is not None and not _rt.done():
            _rt.cancel()
        append_state["target"] = None
        append_state["items"] = []
        append_state["task"] = None
        append_state["flush_task"] = None
        append_state["event"] = None
        append_state["comment_fetched"] = set()
        append_state["range_pending"] = None
        append_state["range_task"] = None

    async def _append_timeout(event):
        """追加模式 5 分钟有效：到点还没发文件就退出。追加正在跑的时候不退出。"""
        try:
            while True:
                _left = append_state.get("until", 0) - time.time()
                if _left <= 0:
                    break
                await asyncio.sleep(min(_left, 5))
            if append_state.get("flush_task") is not None and not append_state["flush_task"].done():
                return
            if append_state.get("target") is not None:
                _append_clear()
                try:
                    await event.reply("追加模式超时了（5 分钟没发文件），已退出。想追加再发一次链接。")
                except Exception:
                    pass
        except asyncio.CancelledError:
            pass

    async def _detect_start_batch(user_id, anchor_id):
        """在 Bot 对话里找两个 /start 之间的那一批媒体消息。
        锚点可以是 /start 本身，也可以是那批里的任意一条内容。
        找到就返回按 id 升序的媒体消息列表；找不到 /start 边界就返回 None，
        调用方按老办法只取单条。"""
        try:
            _anchor = await client.get_messages(user_id, ids=anchor_id)
        except Exception:
            return None
        if _anchor is None:
            return None
        _atext = (getattr(_anchor, "text", None) or "").strip()
        _anchor_is_start = _atext.startswith("/start") and getattr(_anchor, "out", False)
        # 批次起点：锚点本身是 /start 就用它，否则往前找最近的一个 /start
        _start_id = None
        if _anchor_is_start:
            _start_id = anchor_id
        else:
            try:
                async for _m in client.iter_messages(user_id, max_id=anchor_id, limit=500):
                    _t = (getattr(_m, "text", None) or "").strip()
                    if _t.startswith("/start") and getattr(_m, "out", False):
                        _start_id = _m.id
                        break
            except Exception:
                return None
        if _start_id is None:
            return None
        # 批次终点：起点之后下一个 /start；没有就是最新一批，取到结尾
        _end_id = None
        try:
            async for _m in client.iter_messages(user_id, min_id=_start_id, reverse=True, limit=500):
                _t = (getattr(_m, "text", None) or "").strip()
                if _t.startswith("/start") and getattr(_m, "out", False):
                    _end_id = _m.id
                    break
        except Exception:
            return None
        # 收集起点之后、终点之前（或到结尾）的媒体消息
        _media = []
        try:
            if _end_id:
                _it = client.iter_messages(user_id, min_id=_start_id, max_id=_end_id, reverse=True, limit=500)
            else:
                _it = client.iter_messages(user_id, min_id=_start_id, reverse=True, limit=500)
            async for _m in _it:
                if getattr(_m, "media", None):
                    _media.append(_m)
        except Exception:
            return None
        if not _media:
            return None
        return _media

    async def _append_add_tg_single(user_id, msg_id, event):
        """追加里单条 tg://openmessage 链接：先试两个 /start 之间的一批（Bot 对话里），
        找到就整批进追加；找不到 /start 边界就按老办法，只取那条消息 + 同相册的兄弟，放进追加缓冲。"""
        # 1) 先试 /start 批次
        _batch = await _detect_start_batch(user_id, msg_id)
        if _batch:
            for _m in _batch:
                append_state["items"].append((None, _m))
            append_state["last_arrival"] = time.time()
            if append_state.get("flush_task") is None or append_state["flush_task"].done():
                append_state["flush_task"] = asyncio.create_task(flush_append_buffer())
            await event.reply(
                f"已识别到两个 /start 之间的一批：共 {len(_batch)} 个文件加入追加，发完点“发完了”立刻开始，不点就等 60 秒没新文件自动开始，重复的会自动跳过。",
                buttons=[[Button.inline("✅ 发完了，开始追加", b"append_flush")]])
            return len(_batch)
        # 2) 老办法：单条 + 同相册
        try:
            _post = await client.get_messages(user_id, ids=msg_id)
        except Exception as e:
            await event.reply(f"这个链接取不到消息（{e}），追加模式还在，换个链接再发。")
            return 0
        if _post is None:
            await event.reply("这个链接取不到消息，追加模式还在，换个链接再发。")
            return 0
        _msgs = [_post]
        _gid = getattr(_post, "grouped_id", None)
        if _gid:
            try:
                async for _m in client.iter_messages(user_id, min_id=msg_id - 10, max_id=msg_id + 10):
                    if getattr(_m, "grouped_id", None) == _gid and _m.id != msg_id:
                        _msgs.append(_m)
                _msgs.sort(key=lambda x: x.id)
            except Exception:
                pass
        _media = [m for m in _msgs if getattr(m, "media", None)]
        if not _media:
            await event.reply("这个链接的消息没有媒体可追加，追加模式还在，换个链接再发。")
            return 0
        for _m in _media:
            append_state["items"].append((None, _m))
        append_state["last_arrival"] = time.time()
        if append_state.get("flush_task") is None or append_state["flush_task"].done():
            append_state["flush_task"] = asyncio.create_task(flush_append_buffer())
        await event.reply(
            f"链接已收到：{len(_media)} 个文件加入追加，发完点“发完了”立刻开始，不点就等 60 秒没新文件自动开始，重复的会自动跳过。",
            buttons=[[Button.inline("✅ 发完了，开始追加", b"append_flush")]])
        return len(_media)

    async def _range_pending_timeout():
        """等 10 秒没来第二条 tg 链接，就把暂存的第一条按单条处理。"""
        try:
            await asyncio.sleep(10)
            _pend = append_state.get("range_pending")
            if _pend is None:
                return
            append_state["range_pending"] = None
            append_state["range_task"] = None
            if append_state.get("target") is None:
                return
            _uid, _mid, _ev = _pend
            await _append_add_tg_single(_uid, _mid, _ev)
        except asyncio.CancelledError:
            pass

    async def _append_fetch_comments(src_ref, src_post_id):
        """追加用：取源帖的评论串媒体。返回带媒体的评论消息列表（时间正序）。
        取不到（没评论串、被删、没权限）就返回 []，不报错，追加只走帖子本身。"""
        _comments = []
        try:
            _ent = await client.get_entity(src_ref)
        except Exception as e:
            print(f"  追加取评论：拿不到源频道（{e}）", flush=True)
            return []
        try:
            _disc = await client(GetDiscussionMessageRequest(peer=_ent, msg_id=src_post_id))
            if _disc.messages:
                async for _m in client.iter_messages(_ent, reply_to=src_post_id):
                    _comments.append(_m)
                _comments.reverse()
                if not _comments:
                    # 讨论串是空的：试试后面紧挨着的内容（#话题分组的套图）
                    try:
                        async for _m in client.iter_messages(_ent, min_id=src_post_id, max_id=src_post_id + 500, reverse=True):
                            _txt = raw_text_of(_m)
                            if _txt and "#" in _txt:
                                break
                            if _m.media:
                                _comments.append(_m)
                    except Exception:
                        pass
        except Exception:
            # 备用：直接按 reply_to 读回复
            try:
                _comments = []
                async for _m in client.iter_messages(_ent, reply_to=src_post_id):
                    _comments.append(_m)
                _comments.reverse()
            except Exception as e:
                print(f"  追加取评论失败（{e}），只追加帖子本身", flush=True)
                return []
        _media = [m for m in _comments if getattr(m, "media", None)]
        if _media:
            print(f"  追加取评论：源帖 {src_post_id} 评论区媒体 {len(_media)} 个", flush=True)
        return _media

    async def flush_append_buffer():
        """追加冲刷：等 60 秒没新文件就开追加（兜底）；平时发完点“发完了”按钮立刻冲。
        追加时又来了新文件，做完这批再追加下一批。缓冲空了就退出冲刷任务，
        不清追加模式——追加模式只由 5 分钟超时或取消来退出，这样晚到的文件还能继续收，按钮也还管用。"""
        _t = append_state.get("task")
        if _t is not None and not _t.done():
            _t.cancel()
        append_state["task"] = None
        try:
            while True:
                # 等 60 秒没新消息，认为这一波到齐了；缓冲空了就先退出冲刷任务，
                # 不清追加模式，再来文件时会重新起冲刷
                while True:
                    await asyncio.sleep(0.5)
                    if append_state.get("target") is None:
                        return
                    if not append_state["items"]:
                        return
                    if time.time() - append_state["last_arrival"] >= 60.0:
                        break
                _items = append_state["items"]
                append_state["items"] = []
                _target, _post_id = append_state["target"]
                _event = append_state["event"]
                _tmp = Path(tempfile.mkdtemp(prefix="copy_listener_append_"))
                _failed = [0, 0, 0]
                job_state["running"] = True
                job_state["kind"] = "append"
                job_state["job_id"] = None
                job_state["desc"] = f"帖子 {_post_id}"
                job_state["progress"] = "正在比对已有文件…"
                try:
                    await _require_dest_discussion(client, _target)
                    # 读目标帖 + 相册兄弟 + 评论区回复的指纹，重复的跳过，不用下载
                    _existing = set()
                    try:
                        _tpost = await client.get_messages(_target, ids=_post_id)
                        if _tpost is not None:
                            _fp = _file_fp(_tpost)
                            if _fp:
                                _existing.add(_fp)
                            _gid = getattr(_tpost, "grouped_id", None)
                            if _gid:
                                _sib = await client.get_messages(_target, ids=list(range(max(1, _post_id - 10), _post_id + 11)))
                                for _m in (_sib or []):
                                    if _m and getattr(_m, "grouped_id", None) == _gid:
                                        _fp2 = _file_fp(_m)
                                        if _fp2:
                                            _existing.add(_fp2)
                        _root = await _dest_discussion_root(client, _target, _post_id)
                        if _root is not None:
                            _replies = await client.get_messages(_root.chat_id, reply_to=_root.id, limit=500)
                            for _m in (_replies or []):
                                _fp3 = _file_fp(_m)
                                if _fp3:
                                    _existing.add(_fp3)
                    except Exception as e:
                        print(f"  追加读已有指纹失败（{e}），按全部是新的处理", flush=True)
                    _msgs = sorted([_m for _e, _m in _items], key=lambda m: m.id)
                    _dl = {_m.id: ((_e.client or client) if _e is not None else client) for _e, _m in _items}
                    _new = 0
                    _dup = 0
                    _sent = 0
                    _n_downloaded = 0
                    # 比对完先提示：新加几个、重复几个（只数带媒体能下的，网页预览那种不算）
                    _n_pre_new = 0
                    _n_pre_dup = 0
                    _seen_pre = set(_existing)
                    for _m in _msgs:
                        if not getattr(_m, "media", None):
                            continue
                        if getattr(_m, "file", None) is None:
                            continue
                        _fp = _file_fp(_m)
                        if _fp is not None and _fp in _seen_pre:
                            _n_pre_dup += 1
                        else:
                            _n_pre_new += 1
                            if _fp is not None:
                                _seen_pre.add(_fp)
                    _n_total = _n_pre_new + _n_pre_dup
                    if _event is not None:
                        try:
                            await _event.reply(f"比对完了\n新加：{_n_pre_new} 个，跳过重复：{_n_pre_dup} 个\n开始下载…")
                        except Exception:
                            pass
                    job_state["progress"] = f"已下载 0/{_n_total} 个，已发送 0/{_n_total} 个，跳过重复 {_n_pre_dup} 个"
                    for _chunk in chunks(_msgs, 10):
                        _pairs = []
                        for _m in _chunk:
                            _fp = _file_fp(_m)
                            if _fp is not None and _fp in _existing:
                                _dup += 1
                                print(f"  追加跳过重复（消息 {_m.id}）", flush=True)
                                continue
                            if _fp is not None:
                                _existing.add(_fp)
                            if not getattr(_m, "media", None):
                                continue
                            # 有媒体但没有可下载的文件（比如网页预览），跳过，别让它把整个追加弄崩
                            _mf = getattr(_m, "file", None)
                            if _mf is None:
                                print(f"  追加跳过无文件媒体（消息 {_m.id}）", flush=True)
                                continue
                            if settings_holder["max_file_mb"] and msg_file_size_mb(_m) > settings_holder["max_file_mb"]:
                                _add_fail(_failed, _m)
                                continue
                            traffic_state["used"] = check_and_reserve_traffic_state(
                                args.traffic_file, traffic_state,
                                settings_holder["traffic_limit_gb"], settings_holder["traffic_mode"], int(getattr(_mf, "size", 0) or 0))
                            check_disk(_tmp, settings_holder["min_free_mb"], msg_file_size_mb(_m))
                            _p = await _dl_media(_dl[_m.id], _m, _tmp)
                            if _p:
                                _pairs.append((_m, _p))
                                _n_downloaded += 1
                                job_state["progress"] = f"已下载 {_n_downloaded}/{_n_total} 个，已发送 {_new}/{_n_total} 个，跳过重复 {_dup} 个"
                            else:
                                _add_fail(_failed, _m)
                        if not _pairs:
                            continue
                        _files = [p for _, p in _pairs]
                        _cap_m = next((m for m, _ in _pairs if (raw_text_of(m) or "").strip()), None)
                        _cap = raw_text_of(_cap_m) if _cap_m else None
                        _ce = extract_entities(_cap_m) if _cap_m else None
                        try:
                            await _send_file(
                                client, _target, _files if len(_files) > 1 else _files[0],
                                caption=_cap, entities=_ce, comment_to=_post_id,
                                what="追加到评论区")
                            _new += len(_files)
                            _sent += 1
                            job_state["progress"] = f"已下载 {_n_downloaded}/{_n_total} 个，已发送 {_new}/{_n_total} 个，跳过重复 {_dup} 个"
                        except Exception as e:
                            print(f"  追加整组发失败（{e}），改单张发", flush=True)
                            for _m, _single in _pairs:
                                if not Path(_single).exists():
                                    continue
                                try:
                                    await _send_file(
                                        client, _target, _single,
                                        caption=_cap, entities=_ce, comment_to=_post_id,
                                        what="追加到评论区（单张补发）")
                                    _new += 1
                                    _cap = None
                                    _ce = None
                                    job_state["progress"] = f"已下载 {_n_downloaded}/{_n_total} 个，已发送 {_new}/{_n_total} 个，跳过重复 {_dup} 个"
                                except Exception as e2:
                                    print(f"  追加跳过坏文件（消息 {_m.id}，{e2}）", flush=True)
                                    _add_fail(_failed, _m)
                                finally:
                                    delete_files([_single])
                                await asyncio.sleep(1)
                        finally:
                            delete_files(_files)
                        await asyncio.sleep(1)
                    _reply = f"追加完了\n帖子：{_post_id}\n新加：{_new} 个\n跳过重复：{_dup} 个"
                    if any(_failed):
                        _reply += f"\n失败：{_counts_text(_failed)}"
                    if _event is not None:
                        try:
                            await _event.reply(_reply)
                        except Exception:
                            pass
                    try:
                        shutil.rmtree(_tmp, ignore_errors=True)
                    except Exception:
                        pass
                except CancelledJob:
                    job_state["running"] = False
                    job_state["kind"] = None
                    job_state["desc"] = ""
                    job_state["progress"] = ""
                    job_state["job_id"] = None
                    _append_clear(cancel_flush=False)
                    return
                except Exception as e:
                    print(f"  追加失败（{e}）", flush=True)
                    if _event is not None:
                        try:
                            await _event.reply(f"追加失败了：{e}")
                        except Exception:
                            pass
                    try:
                        shutil.rmtree(_tmp, ignore_errors=True)
                    except Exception:
                        pass
                    job_state["running"] = False
                    job_state["kind"] = None
                    job_state["desc"] = ""
                    job_state["progress"] = ""
                    job_state["job_id"] = None
                    _append_clear(cancel_flush=False)
                    return
                # 追加时又来了新文件，再跑一轮；没新文件就退出追加模式
                if not append_state["items"]:
                    job_state["running"] = False
                    job_state["kind"] = None
                    job_state["desc"] = ""
                    job_state["progress"] = ""
                    job_state["job_id"] = None
                    _append_clear(cancel_flush=False)
                    return
        except asyncio.CancelledError:
            job_state["running"] = False
            job_state["kind"] = None
            job_state["desc"] = ""
            job_state["progress"] = ""
            job_state["job_id"] = None
            return

    async def enqueue_direct_batch(items, mode="auto"):
        if not items:
            return
        first_event = items[0][0]
        job_seq["n"] += 1
        await queue.put((first_event, "direct_batch", (list(items), mode), job_seq["n"]))
        print(f"已入队（无来源批量）：{len(items)} 个，方式 {mode}，队列 {queue.qsize()} 条", flush=True)

    async def direct_batch_task():
        def _take(n):
            batch = direct_state["items"][:n]
            direct_state["items"] = direct_state["items"][n:]
            return batch
        try:
            while True:
                if not direct_state["items"]:
                    return
                # 等 3 秒没新消息，认为这一波到齐了
                while True:
                    await asyncio.sleep(0.5)
                    if not direct_state["items"]:
                        return
                    if time.time() - direct_state["last_arrival"] >= 3.0:
                        break
                if len(direct_state["items"]) == 1:
                    await enqueue_direct_batch(_take(1), mode="normal")
                    continue
                # 多张：跳选项，1 正常转发 / 2 预览+评论，点一下就处理已收到的全部
                direct_state["asking"] = True
                direct_state["choice"] = None
                direct_state["asked_at"] = time.time()
                _ask_event = direct_state["items"][-1][0]
                _opt_buttons = [[Button.inline("1\ufe0f\u20e3 正常转发", b"direct_opt:normal"),
                                 Button.inline("2\ufe0f\u20e3 预览+评论", b"direct_opt:preview")]]
                _opt_text = (f"无来源批量：已收到 {len(direct_state['items'])} 个，选一种：\n"
                             f"1 正常转发：直接搬成一组，不放评论区\n"
                             f"2 预览+评论：新帖放前 4 张照片，评论区放全部\n"
                             f"点之前确认已收到数和你转的数一致，不一致先别点，等它涨上去；180 秒不点就按正常转发搬。")
                try:
                    direct_state["options_msg"] = await _ask_event.reply(_opt_text, buttons=_opt_buttons)
                except Exception:
                    direct_state["options_msg"] = None
                _shown = len(direct_state["items"])
                while True:
                    await asyncio.sleep(0.5)
                    if direct_state["choice"] is not None:
                        break
                    # 有新消息到了，更新选项里的已收到数
                    if len(direct_state["items"]) != _shown and direct_state["options_msg"] is not None:
                        _shown = len(direct_state["items"])
                        _new_text = (f"无来源批量：已收到 {_shown} 个，选一种：\n"
                                     f"1 正常转发：直接搬成一组，不放评论区\n"
                                     f"2 预览+评论：新帖放前 4 张照片，评论区放全部\n"
                                     f"点之前确认已收到数和你转的数一致，不一致先别点，等它涨上去；180 秒不点就按正常转发搬。")
                        try:
                            await direct_state["options_msg"].edit(_new_text, buttons=_opt_buttons)
                        except Exception:
                            pass
                    if time.time() - direct_state["asked_at"] > 180:
                        break
                direct_state["asking"] = False
                _choice = direct_state["choice"] or "normal"
                direct_state["choice"] = None
                direct_state["options_msg"] = None
                current = list(direct_state["items"])
                if not current:
                    continue
                await enqueue_direct_batch(_take(len(current)), mode=_choice)
        finally:
            direct_state["task"] = None
            direct_state["asking"] = False

    async def add_direct_item(event):
        if not dest_holder["channel"]:
            await event.reply("还没设目标频道，先发 /set_dest @新频道 来设，设好再转发这条。")
            return
        _mid = event.message.id
        key = ("direct", event.chat_id, _mid)
        now = time.time()
        if key in recent and now - recent[key] < 300:
            return
        if any(m.id == _mid for _e, m in direct_state["items"]):
            return
        recent[key] = now
        direct_state["items"].append((event, event.message))
        direct_state["last_arrival"] = time.time()
        print(f"无来源批量已收：{len(direct_state['items'])} 个（消息 {_mid}）", flush=True)
        t = direct_state.get("task")
        if t is None or t.done():
            direct_state["task"] = asyncio.create_task(direct_batch_task())

    async def request_cancel():
        """中途取消：正在搬的停下来（下载/上传中 0.5 秒内中断），排队的清掉，
        等选项的无来源批量也清掉。返回一句回给用户的话。
        正在搬时只发“收到取消”，worker 停下来后还会再回一句“已取消”确认。"""
        _running = job_state.get("running")
        _desc = job_state.get("desc", "")
        _q = queue.qsize()
        _pending = len(direct_state.get("items", []))
        _asking = bool(direct_state.get("asking"))
        if not _running and _q == 0 and not _pending and not _asking:
            return "现在没有在搬的，也没有排队的。"
        cancel_kind["kind"] = "all"
        cancel_event.set()
        _cleared = 0
        while not queue.empty():
            try:
                queue.get_nowait()
                queue.task_done()
                _cleared += 1
            except asyncio.QueueEmpty:
                break
        if _pending or _asking:
            # 让等选项的循环退出：items 清空、choice 置位后它看到没东西就直接退出
            direct_state["items"] = []
            direct_state["choice"] = "normal"
        if _running:
            return f"收到取消：正在搬的 {_desc} 停下来就回你，队列里 {_cleared} 条已清。"
        cancel_event.clear()
        return f"已取消：队列里 {_cleared} 条已清，现在没有在搬的。"

    # 命令 + 转发处理，供用户号和 Bot 共用：Bot 收到带来源的转发也走这里入队
    # 菜单输入状态：点菜单按钮后，下一步发的消息当成那个设置的输入值
    pending_input = {"type": None}

    def persist_settings():
        save_settings(settings_holder)

    def bound_list_text():
        b = settings_holder.get("bound_channels", []) or []
        if not b:
            return "还没绑定频道，发 /bind @频道 来绑定，最多绑 8 个。"
        lines = []
        for i, c in enumerate(b, 1):
            cur = " ← 当前" if str(c.get("id")) == str(dest_holder["channel"]) else ""
            lines.append(f"{i}. {c.get('title') or c.get('id')}（{c.get('id')}）{cur}")
        return "已绑定频道：\n" + "\n".join(lines)

    async def send_menu(event):
        """Bot 菜单：/start 后显示，点按钮设置，不用记命令。"""
        b = settings_holder.get("bound_channels", []) or []
        s = settings_holder.get("sync_channels", []) or []
        rows = []
        rows.append([Button.inline("📈 进度", b"menu_progress")])
        rows.append([Button.inline("搬运设置", b"menu_channels"), Button.inline("同步设置", b"menu_sync")])
        rows.append([Button.inline("📊 流量相关", b"menu_traffic_sub"), Button.inline("⚙️ 设置", b"menu_settings")])
        rows.append([Button.inline("❓ 帮助", b"menu_help"), Button.inline("❌ 取消搬运", b"menu_cancel")])
        _d_raw = dest_holder["channel"]
        _d = "还没设"
        if _d_raw:
            # 先在已绑定里找名字，找到了就显示名字，不显示数字
            _found = None
            for _c in b:
                if str(_c.get("id")) == str(_d_raw):
                    _found = _c.get("title")
                    break
            if _found:
                _d = _found
            else:
                # 没绑定过就现查一下名字，查不到才显示数字
                try:
                    _ent = await client.get_entity(parse_dest(str(_d_raw)))
                    _d = getattr(_ent, "title", None) or getattr(_ent, "username", None) or str(_d_raw)
                except Exception:
                    _d = str(_d_raw)
        await event.reply(
            f"菜单（当前目标：{_d}，已绑 {len(b)} 个频道，同步 {len(s)} 个频道）\n"
            f"点下面按钮切换频道或改设置，改完重启也记得住。",
            buttons=rows)

    async def send_channels_menu(event):
        """搬运频道子菜单：绑定的频道每行两个，点一下就切换目标频道。"""
        b = settings_holder.get("bound_channels", []) or []
        rows = []
        for _i in range(0, min(len(b), 8), 2):
            _pair = b[_i:_i + 2]
            rows.append([Button.inline(f"📺 {c.get('title') or c.get('id')}", f"dest:{c.get('id')}".encode()[:64]) for c in _pair])
        rows.append([Button.inline("➕ 绑定新频道", b"bind_new"), Button.inline("🗑️ 删除绑定", b"del_bind")])
        rows.append([Button.inline("↩️ 返回菜单", b"menu_back")])
        _d_raw = dest_holder["channel"]
        _d = "还没设"
        if _d_raw:
            _found = next((c.get("title") for c in b if str(c.get("id")) == str(_d_raw)), None)
            _d = _found or str(_d_raw)
        await event.respond(
            f"搬运频道（{len(b)} 个，最多 8 个）\n当前目标：{_d}\n点一下切换目标频道。",
            buttons=rows)

    async def send_sync_menu(event):
        """同步频道子菜单：同步源频道每行两个，和搬运频道一个格式；数量不限。
        每个源后面跟它同步到的目标频道，点一下看详情、改目标。"""
        s = settings_holder.get("sync_channels", []) or []
        rows = []
        for _i in range(0, len(s), 2):
            _pair = s[_i:_i + 2]
            _btns = []
            for c in _pair:
                _dn = _sync_dest_name(c.get("dest") or dest_holder.get("channel"))
                _btns.append(Button.inline(f"📺 {c.get('title') or c.get('id')} → {_dn}", f"sync_info:{c.get('id')}".encode()[:64]))
            rows.append(_btns)
        rows.append([Button.inline("➕ 添加源频道", b"sync_add"), Button.inline("🗑️ 删除同步频道", b"sync_del")])
        rows.append([Button.inline("↩️ 返回菜单", b"menu_back")])
        _d_raw = dest_holder["channel"]
        _d = "还没设"
        if _d_raw:
            _b = settings_holder.get("bound_channels", []) or []
            _found = next((c.get("title") for c in _b if str(c.get("id")) == str(_d_raw)), None)
            _d = _found or str(_d_raw)
        await event.respond(
            f"同步频道（{len(s)} 个，不限数量）",
            buttons=rows)

    async def process_event(event):
        text = (event.message.text or "").strip()
        # 中途取消：/cancel 或 /取消，正在搬的停下来，排队的清掉；追加模式也一起退出
        if text in ("/cancel", "/取消", "/stop", "取消"):
            if append_state.get("target") is not None:
                _append_clear()
            await event.reply(await request_cancel())
            return
        # 查进度：/进度，正在搬就回组数和条数，没在搬就说一声
        if text in ("/进度", "/progress"):
            await event.reply(_progress_text())
            return
        # 无来源批量等选 1 / 2：正在等点选项时，不用回数字，点上面两个按钮就行
        if direct_state.get("asking") and not event.message.media and text:
            if text.isdigit() or text in ("够了", "就这些"):
                await event.reply("不用回数字，点上面 1 正常转发 / 2 预览+评论 选一下就行。")
                return
        # 菜单等待输入：点按钮后发的下一条消息当成输入值
        if pending_input.get("type") and not text.startswith("/"):
            ptype = pending_input["type"]
            pending_input["type"] = None
            if ptype == "bind":
                new_dest = parse_dest(text)
                try:
                    ent = await client.get_entity(new_dest)
                    title = getattr(ent, "title", None) or getattr(ent, "username", None) or str(new_dest)
                except Exception as e:
                    await event.reply(f"绑定失败，找不到这个频道：{e}")
                    return
                b = settings_holder.get("bound_channels", []) or []
                if len(b) >= 8:
                    await event.reply("最多绑 8 个频道，先发 /unbind @频道 解绑一个再绑。")
                    return
                if any(str(c.get("id")) == str(new_dest) for c in b):
                    await event.reply(f"这个频道已经绑过了：{title}（{new_dest}）")
                    return
                b.append({"id": str(new_dest), "title": title})
                settings_holder["bound_channels"] = b
                persist_settings()
                await event.reply(f"已绑定：{title}（{new_dest}）")
                await send_channels_menu(event)
                return
            if ptype == "sync_add":
                new_dest = parse_dest(text)
                try:
                    ent = await client.get_entity(new_dest)
                    title = getattr(ent, "title", None) or getattr(ent, "username", None) or str(new_dest)
                except Exception as e:
                    await event.reply(f"添加失败，找不到这个频道：{e}")
                    return
                s = settings_holder.get("sync_channels", []) or []
                if any(str(c.get("id")) == str(new_dest) for c in s):
                    await event.reply(f"这个频道已经在同步了：{title}（{new_dest}）")
                    return
                # 只搬加上之后的新帖子：记下当前最新一条的编号，不补历史
                _last_id = 0
                try:
                    _latest = await client.get_messages(ent, limit=1)
                    if _latest:
                        _last_id = _latest[0].id
                except Exception:
                    _last_id = 0
                s.append({"id": str(new_dest), "title": title, "last_id": _last_id,
                          "dest": str(dest_holder.get("channel")) if dest_holder.get("channel") else None})
                settings_holder["sync_channels"] = s
                persist_settings()
                await event.reply(
                    f"已添加同步频道：{title}（{new_dest}）\n"
                    f"同步到：{_sync_dest_name(dest_holder.get('channel'))}")
                await send_sync_menu(event)
                return
            if ptype == "traffic_limit":
                try:
                    v = float(text)
                    if v < 0:
                        raise ValueError()
                except ValueError:
                    await event.reply("流量限额要是数字，单位 GB，比如 5000，0 = 不限。")
                    return
                settings_holder["traffic_limit_gb"] = v
                persist_settings()
                await event.reply(f"已改流量限额：{v}GB，0 = 不限。")
                return
            if ptype == "traffic_mode":
                if text not in ("both", "out"):
                    await event.reply("流量计费只能填 both（双向 x2）或 out（只算出站 x1）。")
                    return
                settings_holder["traffic_mode"] = text
                persist_settings()
                await event.reply(f"已改流量计费：{text}。")
                return
            if ptype in ("max_file", "max_cache", "min_free"):
                try:
                    v = int(text)
                    if v < 0:
                        raise ValueError()
                except ValueError:
                    await event.reply("要是数字，单位 MB，比如 10240。")
                    return
                key = {"max_file": "max_file_mb", "max_cache": "max_cache_mb", "min_free": "min_free_mb"}[ptype]
                settings_holder[key] = v
                persist_settings()
                await event.reply(f"已改：{key} = {v}MB。")
                return
            if ptype == "report_hour":
                try:
                    v = int(text)
                    if v < 0 or v > 23:
                        raise ValueError()
                except ValueError:
                    await event.reply("日报时间要是 0-23 的数字，0 = 不推，比如 8。")
                    return
                settings_holder["daily_report_hour"] = v
                persist_settings()
                await event.reply(f"已改日报时间：每天 {v} 点推，0 = 不推。")
                return
            if ptype == "traffic_day":
                try:
                    v = int(text)
                    if v < 1 or v > 28:
                        raise ValueError()
                except ValueError:
                    await event.reply("清零日只能是 1-28。")
                    return
                traffic_state["reset_day"] = v
                save_traffic_state(args.traffic_file, traffic_state)
                await event.reply(f"已改成每月 {v} 号清零流量。")
                return
        # --- 菜单 ---
        if text in ("/start", "/menu", "/菜单"):
            await send_menu(event)
            return
        if text.startswith("/bind") or text.startswith("/绑定"):
            parts = text.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                pending_input["type"] = "bind"
                await event.reply("发一个要绑定的频道过来，比如 @你的频道 或 -1001234567890")
                return
            pending_input["type"] = "bind"
            # 复用上面的输入处理：把这条当成输入值
            text = parts[1].strip()
            # 直接走 bind 输入逻辑
            new_dest = parse_dest(text)
            try:
                ent = await client.get_entity(new_dest)
                title = getattr(ent, "title", None) or getattr(ent, "username", None) or str(new_dest)
            except Exception as e:
                await event.reply(f"绑定失败，找不到这个频道：{e}")
                pending_input["type"] = None
                return
            b = settings_holder.get("bound_channels", []) or []
            if len(b) >= 8:
                await event.reply("最多绑 8 个频道，先发 /unbind @频道 解绑一个再绑。")
                pending_input["type"] = None
                return
            if any(str(c.get("id")) == str(new_dest) for c in b):
                await event.reply(f"这个频道已经绑过了：{title}（{new_dest}）")
                pending_input["type"] = None
                return
            b.append({"id": str(new_dest), "title": title})
            settings_holder["bound_channels"] = b
            persist_settings()
            pending_input["type"] = None
            await event.reply(f"已绑定：{title}（{new_dest}），以后在菜单里点一下就能切过去。")
            return
        if text.startswith("/unbind") or text.startswith("/解绑"):
            parts = text.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                await event.reply(f"用法：/unbind @频道\n{bound_list_text()}")
                return
            target = parse_dest(parts[1].strip())
            b = settings_holder.get("bound_channels", []) or []
            nb = [c for c in b if str(c.get("id")) != str(target)]
            if len(nb) == len(b):
                await event.reply(f"没找到这个绑定：{target}\n{bound_list_text()}")
                return
            settings_holder["bound_channels"] = nb
            persist_settings()
            await event.reply(f"已解绑：{target}\n{bound_list_text()}")
            return
        if text in ("/bound", "/已绑定", "/bindlist"):
            await event.reply(bound_list_text())
            return
        if text.startswith("/set_traffic_limit"):
            parts = text.split()
            if len(parts) < 2:
                pending_input["type"] = "traffic_limit"
                await event.reply(f"发一个新的流量限额过来，单位 GB，比如 5000，0 = 不限。当前是 {settings_holder['traffic_limit_gb']}GB。")
                return
            try:
                v = float(parts[1])
            except ValueError:
                await event.reply("流量限额要是数字，单位 GB，比如 5000，0 = 不限。")
                return
            settings_holder["traffic_limit_gb"] = v
            persist_settings()
            await event.reply(f"已改流量限额：{v}GB，0 = 不限。")
            return
        if text.startswith("/set_traffic_mode"):
            parts = text.split()
            if len(parts) < 2:
                pending_input["type"] = "traffic_mode"
                await event.reply(f"发 both（双向 x2）或 out（只算出站 x1）过来。当前是 {settings_holder['traffic_mode']}。")
                return
            if parts[1] not in ("both", "out"):
                await event.reply("只能填 both 或 out。")
                return
            settings_holder["traffic_mode"] = parts[1]
            persist_settings()
            await event.reply(f"已改流量计费：{parts[1]}。")
            return
        if text.startswith("/set_maxfile"):
            parts = text.split()
            if len(parts) < 2:
                pending_input["type"] = "max_file"
                await event.reply(f"发一个新的单文件上限过来，单位 MB，比如 10240。当前是 {settings_holder['max_file_mb']}MB。")
                return
            try:
                settings_holder["max_file_mb"] = int(parts[1])
                persist_settings()
                await event.reply(f"已改单文件上限：{parts[1]}MB。")
            except ValueError:
                await event.reply("要是数字，单位 MB，比如 10240。")
            return
        if text.startswith("/set_cache"):
            parts = text.split()
            if len(parts) < 2:
                pending_input["type"] = "max_cache"
                await event.reply(f"发一个新的缓存上限过来，单位 MB，比如 10240。当前是 {settings_holder['max_cache_mb']}MB。")
                return
            try:
                settings_holder["max_cache_mb"] = int(parts[1])
                persist_settings()
                await event.reply(f"已改缓存上限：{parts[1]}MB。")
            except ValueError:
                await event.reply("要是数字，单位 MB，比如 10240。")
            return
        if text.startswith("/set_minfree"):
            parts = text.split()
            if len(parts) < 2:
                pending_input["type"] = "min_free"
                await event.reply(f"发一个新的磁盘预留过来，单位 MB，比如 500。当前是 {settings_holder['min_free_mb']}MB。")
                return
            try:
                settings_holder["min_free_mb"] = int(parts[1])
                persist_settings()
                await event.reply(f"已改磁盘预留：{parts[1]}MB。")
            except ValueError:
                await event.reply("要是数字，单位 MB，比如 500。")
            return
        if text.startswith("/set_report_hour") or text.startswith("/set_hour"):
            parts = text.split()
            if len(parts) < 2:
                pending_input["type"] = "report_hour"
                await event.reply(f"发一个新的日报时间过来，0-23，比如 8，0 = 不推。当前是 {settings_holder['daily_report_hour']} 点。")
                return
            try:
                v = int(parts[1])
                if v < 0 or v > 23:
                    raise ValueError()
                settings_holder["daily_report_hour"] = v
                persist_settings()
                await event.reply(f"已改日报时间：每天 {v} 点推，0 = 不推。")
            except ValueError:
                await event.reply("日报时间要是 0-23 的数字，0 = 不推。")
            return
        # --- 先处理换频道命令，不用上服务器 ---
        if text.startswith("/set_dest") or text.startswith("/set_channel") or text.startswith("/目标频道"):
            parts = text.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                # 没给频道就显示已绑定的，点一下就能切
                await event.reply(f"发一个频道过来，比如 @新频道 或 -1001234567890\n\n{bound_list_text()}\n\n也可以发 /start 打开菜单点一下切换。")
                return
            new_dest = parse_dest(parts[1].strip())
            try:
                ent = await client.get_entity(new_dest)
                title = getattr(ent, "title", None) or getattr(ent, "username", None) or str(new_dest)
            except Exception as e:
                await event.reply(f"换频道失败，找不到这个频道：{e}\n请确认频道名/ID 对不对，你的号是不是它的管理员。")
                return
            dest_holder["channel"] = new_dest
            save_dest_to_file(new_dest)
            await event.reply(f"已换目标频道：{title}（{new_dest}），之后转发的都搬到这里。")
            print(f"目标频道已改为：{new_dest}", flush=True)
            return
        if text in ("/dest", "/目标", "/current"):
            if dest_holder["channel"]:
                _cur = dest_holder["channel"]
                _name = None
                for _c in (settings_holder.get("bound_channels", []) or []):
                    if str(_c.get("id")) == str(_cur):
                        _name = _c.get("title")
                        break
                if _name:
                    await event.reply(f"当前目标频道：{_name}（{_cur}）")
                else:
                    try:
                        _ent = await client.get_entity(parse_dest(str(_cur)))
                        _t = getattr(_ent, "title", None) or getattr(_ent, "username", None) or str(_cur)
                        await event.reply(f"当前目标频道：{_t}（{_cur}）")
                    except Exception:
                        await event.reply(f"当前目标频道：{_cur}")
            else:
                await event.reply("还没设目标频道，发 /set_dest @新频道 来设。")
            return
        if text in ("/help", "/帮助"):
            _d = dest_holder["channel"] if dest_holder["channel"] else "还没设，发 /set_dest @新频道"
            await event.reply(
                "用法：\n"
                "· 转发喜欢的频道帖子到收藏夹（或发给我），自动搬到目标频道\n"
                "· 也可以转发给 Bot（给了 --bot-token 时）：转发到 Bot 会带来源，第三方转发到收藏夹不带来源时用这个\n"
                "· 发 /start 打开菜单，点按钮切换频道或改设置\n"
                "· /set_dest @新频道：设 / 换目标频道\n"
                "· /bind @频道：绑定频道（最多 8 个），/bound 看已绑定的，/unbind @频道 解绑\n"
                "· /dest：看当前目标频道\n"
                "· /cache：看缓存限制（单文件/一批/剩余磁盘）\n"
                "· /traffic：看本账期流量已用 / 还剩多少\n"
                "· /today：看当日用了多少流量\n"
                "· /set_traffic_day 15：改每月几号清零流量（1-28）\n"
                "· /set_traffic_limit 5000：改流量限额 GB，0 = 不限\n"
                "· /set_traffic_mode both/out：改流量计费\n"
                "· /set_maxfile 10240：改单文件上限 MB\n"
                "· /set_cache 10240：改缓存上限 MB\n"
                "· /set_minfree 500：改磁盘预留 MB\n"
                "· /set_report_hour 8：改日报时间，0 = 不推\n"
                f"· 每天早上 {settings_holder['daily_report_hour']} 点自动推昨日流量统计\n"
                "· /cancel：取消正在搬的 + 清掉排队的，菜单里也有“取消搬运”按钮\n"
                "· /进度：看正在搬的进行到哪了，菜单里也有“进度”按钮\n"
                f"· 当前目标频道：{_d}\n"
                f"· {bound_list_text()}")
            return
        if text.startswith("/set_traffic_day"):
            parts = text.split()
            if len(parts) < 2:
                await event.reply(f"用法：/set_traffic_day 15\n当前每月 {traffic_state.get('reset_day', 1)} 号清零，下次清零是 {next_reset_for(datetime.now(TZ).date(), traffic_state.get('reset_day', 1))}。")
                return
            try:
                day = int(parts[1])
            except ValueError:
                await event.reply("重置日要是数字，1-28，比如 /set_traffic_day 15")
                return
            if day < 1 or day > 28:
                await event.reply("重置日只能是 1-28，29/30/31 号有的月份没有，设不了。")
                return
            old_day = traffic_state.get("reset_day", 1)
            # 改重置日：当前账期用量保留到下个账期，不立刻清零（防低估用量超流量）
            traffic_state["reset_day"] = day
            new_period = period_start_for(datetime.now(TZ).date(), day).strftime("%Y-%m-%d")
            nxt = next_reset_for(datetime.now(TZ).date(), day)
            # 账期起点变了，但用量保留，设成新账期起点，下次到重置日再清零
            traffic_state["month"] = new_period
            save_traffic_state(args.traffic_file, traffic_state)
            await event.reply(
                f"已改成每月 {day} 号清零流量（原来每月 {old_day} 号）。\n"
                f"当前账期用量 {traffic_state['used'] / 1024**3:.2f}GB 保留到下个账期，"
                f"下次清零是 {nxt}，到那天自动清零。重启脚本也记得住。")
            print(f"流量重置日已改为每月 {day} 号，下次清零 {nxt}", flush=True)
            return
        if text in ("/traffic", "/流量"):
            # 到了重置日就清零
            cur_state = load_traffic_state(args.traffic_file, reset_day=traffic_state.get("reset_day", 1))
            if cur_state["month"] != traffic_state["month"]:
                traffic_state.update(cur_state)
            cur_used = traffic_state["used"]
            cur_month = traffic_state["month"]
            nxt = next_reset_for(datetime.now(TZ).date(), traffic_state.get("reset_day", 1))
            today = _today_str()
            td = (traffic_state.get("days", {}) or {}).get(today, {"bytes": 0, "files": 0})
            _lim = settings_holder["traffic_limit_gb"]
            _mode = settings_holder["traffic_mode"]
            if _lim:
                await event.reply(
                    f"流量（{_mode}，x{traffic_mult(_mode)}）：\n"
                    f"今日 {today} 用了 {td['bytes'] / 1024**3:.2f}GB（{td['files']} 个文件）\n"
                    f"本账期 {cur_month} 起已用 {cur_used / 1024**3:.2f}GB / "
                    f"限额 {_lim}GB\n"
                    f"还剩 {_lim - cur_used / 1024**3:.2f:.2f}GB，"
                    f"每月 {traffic_state.get('reset_day', 1)} 号清零，下次 {nxt}，"
                    f"超了会自动停。")
            else:
                await event.reply(f"流量不限额，本账期已用 {cur_used / 1024**3:.2f}GB，今日用了 {td['bytes'] / 1024**3:.2f}GB。")
            return
        if text in ("/today", "/今日", "/当日"):
            today = _today_str()
            td = (traffic_state.get("days", {}) or {}).get(today, {"bytes": 0, "files": 0})
            used_gb = traffic_state["used"] / 1024**3
            _lim = settings_holder["traffic_limit_gb"]
            if _lim:
                await event.reply(
                    f"当日流量（{today}）：用了 {td['bytes'] / 1024**3:.2f}GB，搬了 {td['files']} 个文件\n"
                    f"本账期累计用了 {used_gb:.2f}GB / {_lim}GB，"
                    f"还剩 {_lim - used_gb:.2f}GB。")
            else:
                await event.reply(f"当日流量（{today}）：用了 {td['bytes'] / 1024**3:.2f}GB，搬了 {td['files']} 个文件。")
            return
        if text in ("/cache", "/缓存"):
            free = shutil.disk_usage(".").free / (1024 * 1024)
            await event.reply(
                f"缓存限制：单文件 {settings_holder['max_file_mb']}MB，一批 {settings_holder['max_cache_mb']}MB，"
                f"磁盘剩余低于 {settings_holder['min_free_mb']}MB 就停。\n"
                f"当前磁盘剩余约 {free:.0f}MB。发完一批立即删，不会一直占着。")
            return
        # 追加模式进行中：发来的文件（转发或直接上传）都收进追加缓冲，不走正常搬运。
        # 只收真正带可下载文件的消息；链接的网页预览也算 media，但没有 file，
        # 必须放过去走后面的链接解析，不然会把链接消息本身收进来、追加时因无文件被跳过。
        if append_state.get("target") is not None and getattr(event.message, "file", None) is not None:
            # 追加正在跑的时候，5 分钟到了也不清、不取消正在跑的，让后到的继续排队；
            # 只有没在跑的时候超时才退出（和 _append_timeout 的逻辑一致）
            _flushing = append_state.get("flush_task") is not None and not append_state["flush_task"].done()
            if time.time() > append_state.get("until", 0) and not _flushing:
                _append_clear()
            else:
                append_state["items"].append((event, event.message))
                append_state["last_arrival"] = time.time()
                # 转发也带评论串：按转发来源取源帖的评论区媒体一起追加。
                # 没来源的（重新上传）取不到评论串，只能追加转发的这几个文件。
                try:
                    _fwd = event.message.fwd_from
                    if _fwd and isinstance(getattr(_fwd, "from_id", None), PeerChannel) and getattr(_fwd, "channel_post", None):
                        _sref = int("-100" + str(_fwd.from_id.channel_id))
                        _spid = _fwd.channel_post
                        _ckey = (str(_sref), _spid)
                        if _ckey not in append_state.get("comment_fetched", set()):
                            append_state.setdefault("comment_fetched", set()).add(_ckey)
                            _cmedia = await _append_fetch_comments(_sref, _spid)
                            for _m in _cmedia:
                                append_state["items"].append((None, _m))
                except Exception as e:
                    print(f"  追加取评论失败（{e}）", flush=True)
                if append_state.get("flush_task") is None or append_state["flush_task"].done():
                    append_state["flush_task"] = asyncio.create_task(flush_append_buffer())
                return
        src_ref = src_post_id = None
        _is_forward = False
        # 1) 转发的频道帖子：从转发信息里拿原频道 + 原帖 ID
        fwd = event.message.fwd_from
        if fwd and isinstance(getattr(fwd, "from_id", None), PeerChannel) and getattr(fwd, "channel_post", None):
            src_ref = fwd.from_id.channel_id
            # PeerChannel 的 channel_id 是不带 -100 的数字，转成 -100... 形式
            src_ref = int("-100" + str(src_ref))
            src_post_id = fwd.channel_post
            _is_forward = True
        # 1.5) 首尾两个 tg://openmessage 链接：按号段取一段消息（只在追加模式里用）
        _range = parse_range(event.message.text or "")
        if _range is not None:
            _ruid, _rstart, _rend = _range
            if append_state.get("target") is None:
                await event.reply("发首尾链接要先进入追加模式：先发目标帖的链接，进去后再发首尾两个链接。")
                return
            try:
                _rmsgs = []
                async for _m in client.iter_messages(_ruid, min_id=_rstart - 1, max_id=_rend + 1, reverse=True):
                    if getattr(_m, "media", None):
                        _rmsgs.append(_m)
            except Exception as e:
                await event.reply(f"这段取不到（{e}），追加模式还在，检查一下两个链接是不是同一个对话、号段对不对。")
                return
            if not _rmsgs:
                await event.reply("这段里没有带图片/视频的消息，追加模式还在，换一段再发。")
                return
            for _m in _rmsgs:
                append_state["items"].append((None, _m))
            append_state["last_arrival"] = time.time()
            if append_state.get("flush_task") is None or append_state["flush_task"].done():
                append_state["flush_task"] = asyncio.create_task(flush_append_buffer())
            await event.reply(
                f"号段已收到：{_rstart}～{_rend} 共 {len(_rmsgs)} 个文件加入追加，发完点“发完了”立刻开始，不点就等 60 秒没新文件自动开始，重复的会自动跳过。",
                buttons=[[Button.inline("✅ 发完了，开始追加", b"append_flush")]])
            return
        # 1.6) 单条 tg://openmessage 链接（追加模式）：先暂存 10 秒，等第二条凑成号段；
        # 两条分开发也一样能凑号段。10 秒内没来第二条，就按单条处理。
        if append_state.get("target") is not None and event.message.text:
            _tgm = re.search(r"tg://openmessage\?user_id=(\d+)&message_id=(\d+)", event.message.text)
            if _tgm and parse_range(event.message.text or "") is None:
                _uid = int(_tgm.group(1))
                _mid = int(_tgm.group(2))
                _pend = append_state.get("range_pending")
                if _pend is not None and _pend[0] == _uid:
                    _rt = append_state.get("range_task")
                    if _rt is not None and not _rt.done():
                        _rt.cancel()
                    append_state["range_pending"] = None
                    append_state["range_task"] = None
                    _start, _end = sorted([_pend[1], _mid])
                    try:
                        _rmsgs = []
                        async for _m in client.iter_messages(_uid, min_id=_start - 1, max_id=_end + 1, reverse=True):
                            if getattr(_m, "media", None):
                                _rmsgs.append(_m)
                    except Exception as e:
                        await event.reply(f"这段取不到（{e}），追加模式还在，检查一下两个链接是不是同一个对话、号段对不对。")
                        return
                    if not _rmsgs:
                        await event.reply("这段里没有带图片/视频的消息，追加模式还在，换一段再发。")
                        return
                    for _m in _rmsgs:
                        append_state["items"].append((None, _m))
                    append_state["last_arrival"] = time.time()
                    if append_state.get("flush_task") is None or append_state["flush_task"].done():
                        append_state["flush_task"] = asyncio.create_task(flush_append_buffer())
                    await event.reply(
                        f"号段已收到：{_start}～{_end} 共 {len(_rmsgs)} 个文件加入追加，发完点“发完了”立刻开始，不点就等 60 秒没新文件自动开始，重复的会自动跳过。",
                        buttons=[[Button.inline("✅ 发完了，开始追加", b"append_flush")]])
                    return
                _old = append_state.get("range_task")
                if _old is not None and not _old.done():
                    _old.cancel()
                append_state["range_pending"] = (_uid, _mid, event)
                append_state["range_task"] = asyncio.create_task(_range_pending_timeout())
                await event.reply("已收到第一条链接，等第二条（10 秒内）凑成号段；只发一条的话 10 秒后处理，会先试两个 /start 之间的一批，找不到再按单条处理。")
                return
        # 2) 直接发的链接
        if src_ref is None and event.message.text:
            src_ref, src_post_id = parse_link(event.message.text)
            _is_forward = False
        if src_ref is None or not src_post_id:
            # 3) 没来源的直接转发：第三方把来源去掉了，但图片/视频本身还在 Bot 里，
            # 直接把 Bot 收到的这个文件本身搬到目标频道，不用知道原频道。
            # 注意：这种不知道原帖，就搬不了评论串，只能搬帖子本身。
            if event.message.media:
                # 无来源批量：先收进批量里，单张直接搬，多张问总数再搬
                await add_direct_item(event)
                return
            # 没带转发也没带链接也没文件就静默忽略，不回“没看懂”，不然自己发的回执会循环触发
            return
        if not dest_holder["channel"]:
            await event.reply("还没设目标频道，先发 /set_dest @新频道 来设，设好再转发这条。")
            return
        # 链接里的频道是用户名（比如 shunv667），转发里的频道是数字 ID（-100...）：
        # 同一个帖子两种写法，去重 key 对不上，就会重复搬。链接来时先把用户名换成数字 ID，
        # 和转发统一。解析失败就用原用户名，不影响搬运本身。
        if isinstance(src_ref, str):
            try:
                _ent = await client.get_entity(src_ref)
                _cid = getattr(_ent, "id", None)
                if _cid:
                    src_ref = int("-100" + str(_cid))
            except Exception:
                pass
        # 自己频道帖子的链接 = 追加到那个帖子的评论区（用户已不再搬自己频道的内容，直接追加，不用再问）；
        # 外面频道的链接 / 转发 = 正常搬运，顺便退出追加模式（改主意了）。
        if not _is_forward:
            _own = {str(c.get("id")) for c in (settings_holder.get("bound_channels", []) or [])}
            if dest_holder["channel"]:
                _own.add(str(dest_holder["channel"]))
            if str(src_ref) in _own:
                _flushing = append_state.get("flush_task") is not None and not append_state["flush_task"].done()
                if _flushing:
                    await event.reply("正在追加上一批，稍等一下再发新链接。")
                    return
                append_state["target"] = (src_ref, src_post_id)
                append_state["until"] = time.time() + 300
                append_state["items"] = []
                append_state["last_arrival"] = time.time()
                append_state["event"] = event
                _t = append_state.get("task")
                if _t is not None and not _t.done():
                    _t.cancel()
                append_state["task"] = asyncio.create_task(_append_timeout(event))
                await event.reply(
                    f"追加模式：发要追加到这个帖子的文件或外面频道的链接，5 分钟内有效\n帖子：{src_ref}/{src_post_id}\n发完点“发完了”立刻开始追加，不点就等 60 秒没新文件自动开始，重复的会自动跳过。",
                    buttons=[[Button.inline("✅ 发完了，开始追加", b"append_flush")],
                             [Button.inline("❌ 取消追加", b"append_cancel")]])
                return
        # 追加模式里发外面频道的链接：不走正常搬运，服务器按链接把帖子取下来，媒体放进追加缓冲，
        # 手机不用下载。自己频道的链接上面已经处理过了（进追加模式），到这里的都是外面频道的。
        if append_state.get("target") is not None and not _is_forward:
            try:
                _link_post = await client.get_messages(src_ref, ids=src_post_id)
            except Exception as e:
                await event.reply(f"这个链接取不到帖子（{e}），追加模式还在，换个链接或直接发文件。")
                return
            if _link_post is None:
                await event.reply("这个链接取不到帖子，追加模式还在，换个链接或直接发文件。")
                return
            _link_msgs = [_link_post]
            _lgid = getattr(_link_post, "grouped_id", None)
            if _lgid:
                try:
                    async for _m in client.iter_messages(src_ref, min_id=src_post_id - 10, max_id=src_post_id + 10):
                        if getattr(_m, "grouped_id", None) == _lgid and _m.id != src_post_id:
                            _link_msgs.append(_m)
                    _link_msgs.sort(key=lambda x: x.id)
                except Exception:
                    pass
            _link_media = [m for m in _link_msgs if getattr(m, "media", None)]
            if not _link_media:
                await event.reply("这个链接的帖子没有媒体可追加，追加模式还在，换个链接或直接发文件。")
                return
            for _m in _link_media:
                append_state["items"].append((None, _m))
            # 发链接也带评论串：取源帖的评论区媒体一起追加，重复的冲刷时按指纹跳过
            _n_comment = 0
            try:
                _ckey = (str(src_ref), src_post_id)
                if _ckey not in append_state.get("comment_fetched", set()):
                    append_state.setdefault("comment_fetched", set()).add(_ckey)
                    _cmedia = await _append_fetch_comments(src_ref, src_post_id)
                    for _m in _cmedia:
                        append_state["items"].append((None, _m))
                    _n_comment = len(_cmedia)
            except Exception as e:
                print(f"  追加取评论失败（{e}）", flush=True)
            append_state["last_arrival"] = time.time()
            if append_state.get("flush_task") is None or append_state["flush_task"].done():
                append_state["flush_task"] = asyncio.create_task(flush_append_buffer())
            _n_total = len(_link_media) + _n_comment
            _cmt_txt = f"（含评论区 {_n_comment} 个）" if _n_comment else ""
            await event.reply(
                f"链接已收到：{_n_total} 个文件加入追加{_cmt_txt}，发完点“发完了”立刻开始，不点就等 60 秒没新文件自动开始，重复的会自动跳过。",
                buttons=[[Button.inline("✅ 发完了，开始追加", b"append_flush")]])
            return
        if append_state.get("target") is not None:
            _append_clear()
        # 正常搬运模式里发 Bot 对话的 tg://openmessage 链接：先试两个 /start 之间的一批，
        # 找到就整批当一次搬运（只搬这些 ID，不展开相册、不读评论串；>=10 个走预览+评论，<10 个直接一组）。
        # 找不到 /start 边界就按老办法单条搬。
        if not _is_forward and isinstance(src_ref, int) and src_ref > 0:
            _batch = await _detect_start_batch(src_ref, src_post_id)
            if _batch:
                _bkey = (str(src_ref), "batch", _batch[0].id, _batch[-1].id)
                _now2 = time.time()
                if _bkey in recent and _now2 - recent[_bkey] < 300:
                    await event.reply("这批 5 分钟内已经搬过/正在搬，跳过。")
                    return
                recent[_bkey] = _now2
                _bids = sorted(m.id for m in _batch)
                job_seq["n"] += 1
                await queue.put((event, src_ref, src_post_id, job_seq["n"], _is_forward, _bids))
                print(f"已入队（/start 批次）：{src_ref} / {_bids[0]}～{_bids[-1]} 共 {len(_bids)} 个，队列 {queue.qsize()} 条", flush=True)
                await event.reply(f"已识别到两个 /start 之间的一批：共 {len(_bids)} 个文件，开始搬。")
                return
        key = (str(src_ref), src_post_id)
        now = time.time()
        if key in recent and now - recent[key] < 300:
            await event.reply("这条 5 分钟内已经搬过/正在搬，跳过。")
            return
        recent[key] = now
        # 转发来的相册：先收进缓冲等 2 秒收齐，数够整套就搬整套，不够就只搬转发的几张；
        # 不是相册、或链接来的，直接入队
        # 注意：转发过来的消息本身不带 grouped_id（Telegram 转发时丢了分组信息），
        # 必须去原频道查源帖才能拿到 grouped_id
        _fwd_gid = None
        if _is_forward:
            try:
                _src_msg = await client.get_messages(src_ref, ids=src_post_id)
                _fwd_gid = getattr(_src_msg, "grouped_id", None) if _src_msg else None
            except Exception:
                _fwd_gid = None
        if _fwd_gid:
            _buf = forward_buffer.get(_fwd_gid)
            if _buf is None:
                _buf = forward_buffer[_fwd_gid] = {"items": [], "last_arrival": now, "task": None}
            if all(i[2] != src_post_id for i in _buf["items"]):
                _buf["items"].append((event, src_ref, src_post_id))
            _buf["last_arrival"] = now
            if _buf["task"] is None or _buf["task"].done():
                _buf["task"] = asyncio.create_task(flush_forward_buffer(_fwd_gid))
            return
        job_seq["n"] += 1
        await queue.put((event, src_ref, src_post_id, job_seq["n"], _is_forward, None))
        print(f"已入队：{src_ref} / {src_post_id}，队列 {queue.qsize()} 条", flush=True)

    async def handle_callback(event):
        # 菜单按钮回调：只认主号点的
        if event.sender_id != master_id:
            await event.answer("不是你的 Bot。")
            return
        data = (event.data or b"").decode(errors="ignore")
        # 无来源批量选项：1 正常转发 / 2 预览+评论
        # 追加模式的“发完了”：不等 60 秒空闲，立刻冲刷
        if data == "append_flush":
            if append_state.get("target") is not None and append_state.get("items"):
                append_state["last_arrival"] = 0
                if append_state.get("flush_task") is None or append_state["flush_task"].done():
                    append_state["flush_task"] = asyncio.create_task(flush_append_buffer())
                await event.answer("收到，马上开始追加。")
            elif append_state.get("target") is not None:
                await event.answer("还没收到文件，先发文件再点。")
            else:
                await event.answer("追加已经不在等了。")
            return
        # 追加模式的“取消追加”：退出追加模式，收到的文件不追加
        if data == "append_cancel":
            if append_state.get("target") is not None:
                _append_clear()
                await event.answer("已取消追加。")
            else:
                await event.answer("追加已经不在等了。")
            return
        if data in ("direct_opt:normal", "direct_opt:preview"):
            if not direct_state.get("asking"):
                await event.answer("这批已经处理过了。")
                return
            _choice = "normal" if data.endswith("normal") else "preview"
            direct_state["choice"] = _choice
            await event.answer("已选正常转发" if _choice == "normal" else "已选预览+评论")
            try:
                await event.edit(f"已选：{'1 正常转发' if _choice == 'normal' else '2 预览+评论'}，开始搬 {len(direct_state['items'])} 个……")
            except Exception:
                pass
            return
        # 段2 上的“取消这个搬运”：只停这一个任务，排队的不动
        if data.startswith("cancel_job:"):
            try:
                _jid = int(data.split(":", 1)[1])
            except Exception:
                await event.answer("这个按钮已经失效了。")
                return
            if job_state.get("running") and job_state.get("job_id") == _jid:
                cancel_kind["kind"] = "one"
                cancel_event.set()
                await event.answer("收到，正在停这个搬运")
            else:
                await event.answer("这个任务已经不在搬了。")
            return
        # 切换目标频道：点已绑定的频道
        if data.startswith("dest:"):
            target = data[5:]
            dest_holder["channel"] = parse_dest(target)
            save_dest_to_file(dest_holder["channel"])
            _t_name = next((c.get("title") for c in (settings_holder.get("bound_channels", []) or [])
                            if str(c.get("id")) == str(target)), None) or str(target)
            await event.answer("已切换")
            await event.edit(f"已换目标频道：{_t_name}，之后转发的都搬到这里。")
            return
        if data == "bind_new":
            pending_input["type"] = "bind"
            await event.answer()
            await event.respond("发一个要绑定的频道过来，比如 @你的频道 或 -1001234567890")
            return
        if data == "del_bind":
            await event.answer()
            b = settings_holder.get("bound_channels", []) or []
            if not b:
                await event.respond("还没绑定频道，没什么可删的。")
                return
            rows = []
            for c in b[:8]:
                rows.append([Button.inline(f"❌ {c.get('title') or c.get('id')}", f"unbind:{c.get('id')}".encode()[:64])])
            rows.append([Button.inline("↩️ 返回菜单", b"menu_back")])
            await event.respond("点一下要删除的绑定频道：", buttons=rows)
            return
        if data.startswith("unbind:"):
            target = data[7:]
            b = settings_holder.get("bound_channels", []) or []
            nb = [c for c in b if str(c.get("id")) != str(target)]
            if len(nb) == len(b):
                await event.answer("没找到这个绑定")
                return
            settings_holder["bound_channels"] = nb
            persist_settings()
            await event.answer("已删除")
            await event.edit(f"已删除绑定：{target}\n{bound_list_text()}")
            return
        if data == "menu_channels":
            await event.answer()
            await send_channels_menu(event)
            return
        if data == "menu_sync":
            await event.answer()
            await send_sync_menu(event)
            return
        if data == "sync_add":
            pending_input["type"] = "sync_add"
            await event.answer()
            await event.respond("发一个要同步的源频道过来，比如 @对方频道 或 -1001234567890")
            return
        if data == "sync_del":
            await event.answer()
            s = settings_holder.get("sync_channels", []) or []
            if not s:
                await event.respond("还没加同步频道，没什么可删的。")
                return
            rows = []
            for c in s:
                rows.append([Button.inline(f"❌ {c.get('title') or c.get('id')}", f"sync_unbind:{c.get('id')}".encode()[:64])])
            rows.append([Button.inline("↩️ 返回菜单", b"menu_back")])
            await event.respond("点一下要删除的同步频道：", buttons=rows)
            return
        if data.startswith("sync_unbind:"):
            target = data[12:]
            s = settings_holder.get("sync_channels", []) or []
            ns = [c for c in s if str(c.get("id")) != str(target)]
            if len(ns) == len(s):
                await event.answer("没找到这个同步频道")
                return
            settings_holder["sync_channels"] = ns
            persist_settings()
            # 删掉这个源还没搬的待办批次和已收标记，不留孤儿
            _kept = [p for p in sync_pending if str(p.get("src")) != str(target)]
            _dropped = len(sync_pending) - len(_kept)
            sync_pending[:] = _kept
            for _k in [k for k in sync_seen if str(k[0]) == str(target)]:
                sync_seen.discard(_k)
            for _k in [k for k in list(sync_buffer.keys())]:
                if str(sync_buffer[_k].get("src")) == str(target):
                    sync_buffer.pop(_k, None)
            await event.answer("已删除")
            await event.edit(f"已删除同步频道：{target}\n还剩 {len(ns)} 个同步频道。" + (f"（清掉 {_dropped} 批待搬）" if _dropped else ""))
            return
        if data.startswith("sync_info:"):
            target = data[10:]
            s = settings_holder.get("sync_channels", []) or []
            _c = next((c for c in s if str(c.get("id")) == str(target)), None)
            if _c is None:
                await event.answer("没找到这个同步频道")
                return
            _last = _c.get("last_id") or 0
            _pend = sum(1 for _p in sync_pending if str(_p.get("src")) == str(target))
            _dest = _c.get("dest") or dest_holder.get("channel")
            _dname = _sync_dest_name(_dest)
            await event.answer()
            await event.respond(
                f"同步频道：{_c.get('title') or _c.get('id')}（{_c.get('id')}）\n"
                f"同步到：{_dname}\n"
                f"已同步到第 {_last} 条，排队等搬的有 {_pend} 批。",
                buttons=[
                    [Button.inline("🔄 改目标频道", f"sync_dest:{target}".encode()[:64])],
                    [Button.inline("🗑️ 删除这个同步", f"sync_unbind:{target}".encode()[:64])],
                    [Button.inline("↩️ 返回同步设置", b"menu_sync")],
                ])
            return
        if data.startswith("sync_dest:"):
            target = data[10:]
            s = settings_holder.get("sync_channels", []) or []
            _c = next((c for c in s if str(c.get("id")) == str(target)), None)
            if _c is None:
                await event.answer("没找到这个同步频道")
                return
            b = settings_holder.get("bound_channels", []) or []
            if not b:
                await event.answer()
                await event.respond("还没绑目标频道，先去搬运设置里绑一个。")
                return
            rows = []
            for _i in range(0, min(len(b), 8), 2):
                _pair = b[_i:_i + 2]
                rows.append([Button.inline(f"📺 {c.get('title') or c.get('id')}", f"sync_pickdest:{target}:{c.get('id')}".encode()[:64]) for c in _pair])
            rows.append([Button.inline("↩️ 返回", f"sync_info:{target}".encode()[:64])])
            await event.answer()
            await event.respond(f"“{_c.get('title') or _c.get('id')}”同步到哪个频道？点一下：", buttons=rows)
            return
        if data.startswith("sync_pickdest:"):
            _rest = data[14:]
            if ":" not in _rest:
                await event.answer("参数不对")
                return
            _src, _did = _rest.rsplit(":", 1)
            s = settings_holder.get("sync_channels", []) or []
            _c = next((c for c in s if str(c.get("id")) == str(_src)), None)
            if _c is None:
                await event.answer("没找到这个同步频道")
                return
            _c["dest"] = str(_did)
            persist_settings()
            _dname = _sync_dest_name(_did)
            await event.answer(f"已改成同步到{_dname}")
            await event.edit(
                f"同步频道：{_c.get('title') or _c.get('id')}（{_c.get('id')}）\n"
                f"同步到：{_dname}")
            return
        if data == "menu_traffic_sub":
            await event.answer()
            _d_raw = dest_holder["channel"]
            _d = next((c.get("title") for c in (settings_holder.get("bound_channels", []) or [])
                       if str(c.get("id")) == str(_d_raw)), None) or (str(_d_raw) if _d_raw else "还没设")
            rows = [
                [Button.inline("📊 流量", b"menu_traffic"), Button.inline("📅 今日", b"menu_today")],
                [Button.inline("⚙️ 流量限额", b"menu_limit"), Button.inline("🔄 清零日", b"menu_day")],
                [Button.inline("↩️ 返回菜单", b"menu_back")],
            ]
            await event.respond(f"流量相关（当前目标：{_d}）\n点下面按钮查看或改设置。", buttons=rows)
            return
        if data == "menu_settings":
            await event.answer()
            _d_raw = dest_holder["channel"]
            _d = next((c.get("title") for c in (settings_holder.get("bound_channels", []) or [])
                       if str(c.get("id")) == str(_d_raw)), None) or (str(_d_raw) if _d_raw else "还没设")
            rows = [
                [Button.inline("📁 单文件上限", b"menu_maxfile"), Button.inline("🗂️ 缓存上限", b"menu_maxcache")],
                [Button.inline("💾 磁盘预留", b"menu_minfree"), Button.inline("⏰ 日报时间", b"menu_hour")],
                [Button.inline("🔀 流量计费", b"menu_mode")],
                [Button.inline("↩️ 返回菜单", b"menu_back")],
            ]
            await event.respond(f"设置（当前目标：{_d}）\n点下面按钮改设置，改完重启也记得住。", buttons=rows)
            return
        if data == "menu_back":
            await event.answer()
            await send_menu(event)
            return
        if data == "menu_traffic":
            await event.answer()
            _cur = load_traffic_state(args.traffic_file, reset_day=traffic_state.get("reset_day", 1))
            _lim = settings_holder["traffic_limit_gb"]
            _mode = settings_holder["traffic_mode"]
            await event.respond(f"本账期 {_cur['month']} 起已用 {_cur['used'] / 1024**3:.2f}GB / 限额 {_lim}GB（{_mode}），每月 {traffic_state.get('reset_day', 1)} 号清零。")
            return
        if data == "menu_today":
            await event.answer()
            _today = _today_str()
            _td = (traffic_state.get("days", {}) or {}).get(_today, {"bytes": 0, "files": 0})
            await event.respond(f"当日流量（{_today}）：用了 {_td['bytes'] / 1024**3:.2f}GB，搬了 {_td['files']} 个文件。")
            return
        if data == "menu_limit":
            pending_input["type"] = "traffic_limit"
            await event.answer()
            await event.respond(f"发一个新的流量限额过来，单位 GB，比如 5000，0 = 不限。当前是 {settings_holder['traffic_limit_gb']}GB。")
            return
        if data == "menu_day":
            pending_input["type"] = "traffic_day"
            await event.answer()
            await event.respond(f"发一个新的清零日过来，1-28，比如 15。当前每月 {traffic_state.get('reset_day', 1)} 号清零。")
            return
        if data == "menu_maxfile":
            pending_input["type"] = "max_file"
            await event.answer()
            await event.respond(f"发一个新的单文件上限过来，单位 MB，比如 10240。当前是 {settings_holder['max_file_mb']}MB。")
            return
        if data == "menu_maxcache":
            pending_input["type"] = "max_cache"
            await event.answer()
            await event.respond(f"发一个新的缓存上限过来，单位 MB，比如 10240。当前是 {settings_holder['max_cache_mb']}MB。")
            return
        if data == "menu_minfree":
            pending_input["type"] = "min_free"
            await event.answer()
            await event.respond(f"发一个新的磁盘预留过来，单位 MB，比如 500。当前是 {settings_holder['min_free_mb']}MB。")
            return
        if data == "menu_hour":
            pending_input["type"] = "report_hour"
            await event.answer()
            await event.respond(f"发一个新的日报时间过来，0-23，比如 8，0 = 不推。当前是 {settings_holder['daily_report_hour']} 点。")
            return
        if data == "menu_mode":
            pending_input["type"] = "traffic_mode"
            await event.answer()
            await event.respond(f"发 both（双向 x2）或 out（只算出站 x1）过来。当前是 {settings_holder['traffic_mode']}。")
            return
        if data == "menu_progress":
            await event.answer()
            await event.respond(_progress_text())
            return
        if data == "menu_cancel":
            await event.answer()
            await event.respond(await request_cancel())
            return
        if data == "menu_help":
            await event.answer()
            await event.respond("发 /help 看全部命令，发 /start 打开菜单。")
            return
        await event.answer()

    @client.on(events.NewMessage)
    async def handler(event):
        # 同步源频道的新帖子：先收进同步缓冲，不走正常搬运流程
        _sync = settings_holder.get("sync_channels", []) or []
        _sent = next((c for c in _sync if str(c.get("id")) == str(event.chat_id)), None)
        if _sent is not None:
            _msg = event.message
            if _msg is not None and _msg.id > int(_sent.get("last_id") or 0):
                if getattr(_msg, "action", None) is None:
                    if getattr(_msg, "media", None) or (getattr(_msg, "text", None) or "").strip():
                        _sync_buffer_add(_msg, _sent.get("id"))
            return
        # 用户号只认两处：自己的收藏夹（chat_id == 自己），或主号发给这个号的私聊
        # 注意：收藏夹里的消息是你自己发出去的，out=True，所以不能只听 incoming
        # 关键：发给 Bot 的消息也是 is_private + sender 是主号，但 chat_id 是 Bot 的 ID，
        # 不能认，不然 Bot 里每条都会被用户号和 Bot 各处理一次，第二遍就报“5 分钟内已搬过”
        is_saved = event.chat_id == me.id
        is_private_from_master = event.is_private and event.sender_id == master_id and event.chat_id == master_id
        if args.self_mode:
            if not is_saved:
                return
        else:
            if not is_private_from_master:
                return
        await process_event(event)

    @client.on(events.CallbackQuery)
    async def user_callback(event):
        await handle_callback(event)

    if bot_client is not None:
        @bot_client.on(events.NewMessage)
        async def bot_handler(event):
            # Bot 只认主号发来的私聊（转发给 Bot 的帖子），别人发来的不认
            if not event.is_private or event.sender_id != master_id:
                return
            await process_event(event)

        @bot_client.on(events.CallbackQuery)
        async def bot_callback(event):
            await handle_callback(event)
        print("Bot 触发已开启：把帖子转发给 Bot 就开始搬。", flush=True)
        await asyncio.gather(
            client.run_until_disconnected(),
            bot_client.run_until_disconnected(),
        )
    else:
        await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
