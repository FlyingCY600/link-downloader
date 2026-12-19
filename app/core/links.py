"""链接提取"""
import base64
import re
import urllib.parse


_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)
# 链接，或者单独复制的 B站 BV 号（「BV1xx411c7mD」，不带网址）：BV 号补成视频链接。
# 现在的 BV 号都是 BV1 开头、一共 12 位；前后不能紧挨着字母数字（免得把长串里的一截认成 BV 号），区分大小写
_LINK_RE = re.compile(_URL_RE.pattern + r'|(?<![A-Za-z0-9])(?-i:(BV1[0-9A-Za-z]{9}))(?![A-Za-z0-9])', re.I)


def extract_urls(text):
    """从分享文本中提取所有链接（去重、保持顺序）。单独的 B站 BV 号也算，补成视频链接。"""
    urls, seen = [], set()
    for m in _LINK_RE.finditer(text or ''):
        if m.group(1):                                  # BV 号：同一个视频的完整链接已经在前面出现过就不重复
            bv = m.group(1)
            if any(bv in x for x in urls):
                continue
            u = f'https://www.bilibili.com/video/{bv}'
            if u not in seen:
                seen.add(u)
                urls.append(u)
            continue
        u = m.group(0)
        # 去掉结尾粘上的标点；括号只去不配对的那个（「…/movie_(cut)」是完整链接，「(见 https://a.com/x)」才要去）
        while u and u[-1] in '.,;:!?\'")]}':
            close = u[-1]
            pair = {')': '(', ']': '[', '}': '{'}.get(close)
            if pair and u.count(pair) >= u.count(close):
                break
            u = u[:-1]
        if len(u) > 10 and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


# 迅雷 / 快车 / QQ 旋风的专用链接：里面用 base64 包着真正的地址（可能是网址，也可能是磁力）
_WRAPPED_RE = re.compile(r'\b(thunder|flashget|qqdl)://([A-Za-z0-9+/=_%-]+)(?:&[^\s]*)?', re.I)
_BTIH = r'[0-9a-fA-F]{40}|[A-Za-z2-7]{32}'
# 只复制了特征码（一行里只有它，前面可以有「磁力：」「hash:」这样的说明）：40 位十六进制，或者 32 位 base32
_BARE_HASH_RE = re.compile(r'^[ \t]*(?:[^\s:：/]{0,12}[ \t]*[:：]?[ \t]*)?(?<![0-9A-Za-z])(' + _BTIH + r')[ \t]*$', re.M)
_MAGNET_HEAD_RE = re.compile(r'magnet[ \t]*[:：][ \t]*[?？][ \t]*', re.I)
_URN_RE = re.compile(r'(?<![=A-Za-z0-9&?])(?:xt=)?urn:(btih|btmh):([0-9A-Za-z]+)', re.I)


def _unwrap(kind, body):
    """thunder://… 里面真正的地址，解不出来返回空的"""
    body = urllib.parse.unquote(body).replace('-', '+').replace('_', '/').rstrip('=')
    try:
        raw = base64.b64decode(body + '=' * (-len(body) % 4))
    except ValueError:
        return ''
    for enc in ('utf-8', 'gb18030'):            # 迅雷里有的是 GBK 编码的中文文件名
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return ''
    if kind == 'thunder':
        text = text[2:-2] if text.startswith('AA') and text.endswith('ZZ') else ''
    elif kind == 'flashget':
        text = text.replace('[FLASHGET]', '')
    text = text.strip()
    if re.match(r'https?://', text, re.I):
        return urllib.parse.quote(text, safe="%/:?#[]@!$&'()*+,;=~")      # 里面的中文、空格要编码才是完整的一个网址
    return text if re.match(r'(?:magnet:|ed2k:|ftp://)', text, re.I) else ''


def unwrap_links(text, bare=True):
    """解析之前先把各种写法的链接还原成普通的：迅雷 / 快车 / 旋风链接解开；磁力的冒号问号被输入法换成了全角；
    只有「urn:btih:…」或者只有特征码的，补成完整的磁力链接。别的文字原样不动。
    bare=False：不认只有特征码的（自动看剪贴板时用：程序员复制的 git 提交号也是 40 位，不能一复制就弹提示）。"""
    text = _WRAPPED_RE.sub(lambda m: f' {_unwrap(m.group(1).lower(), m.group(2))} ' if _unwrap(m.group(1).lower(), m.group(2))
                           else m.group(0), text or '')
    text = _MAGNET_HEAD_RE.sub('magnet:?', text)
    text = _URN_RE.sub(lambda m: f' magnet:?xt=urn:{m.group(1).lower()}:{m.group(2)} ', text)

    def full(m):
        h = m.group(1)
        # 32 位的还要像 base32：没有数字的多半是普通英文
        return m.group(0) if len(h) == 32 and not re.search('[2-7]', h) else f'magnet:?xt=urn:btih:{h}'
    return _BARE_HASH_RE.sub(full, text) if bare else text


def no_link_reason(text):
    """没找到能解析的链接时给用户看的话：电驴、FTP 链接是认得出但下不了，说清楚。"""
    text = unwrap_links(text)
    if re.search(r'\bed2k://', text, re.I):
        return '电驴（ed2k）链接这里下不了，这种网络现在也几乎没人用了。可以用迅雷、PikPak 这类有离线下载的试试'
    if re.search(r'\bftp://', text, re.I):
        return 'FTP 链接这里下不了，可以用迅雷或浏览器试试'
    return ''


PLATFORM_NAMES = {
    'Youtube': 'YouTube', 'YoutubeTab': 'YouTube', 'BiliBili': 'B站', 'BilibiliBangumi': 'B站番剧',
    'BiliBiliPlayer': 'B站', 'BilibiliSpaceVideo': 'B站', 'BilibiliOpus': 'B站', 'BiliBiliDynamic': 'B站', 'Twitter': 'X', 'TwitterBroadcast': 'X',
    'TikTok': 'TikTok', 'TikTokPhoto': 'TikTok', 'DouyinShare': '抖音', 'DouyinMix': '抖音', 'Douyin': '抖音', 'KuaishouShare': '快手',
    'XiaoHongShuNote': '小红书', 'WeixinChannels': '视频号',
    'Instagram': 'Instagram', 'Weibo': '微博', 'WeiboVideo': '微博', 'XiaoHongShu': '小红书',
    'Vimeo': 'Vimeo', 'Facebook': 'Facebook', 'Reddit': 'Reddit', 'Twitch': 'Twitch',
    'BiliLive': 'B站', 'HuyaLive': '虎牙', 'DouyuTV': '斗鱼', 'TwitchStream': 'Twitch', 'TwitchVod': 'Twitch', 'TwitchClips': 'Twitch',
    'Ixigua': '西瓜视频', 'Youku': '优酷', 'IqiyiIE': '爱奇艺', 'Generic': '网页', 'HTML5MediaEmbed': '网页',
}


def platform_name(info):
    key = info.get('extractor_key') or info.get('ie_key') or ''
    return PLATFORM_NAMES.get(key, key or '未知')
