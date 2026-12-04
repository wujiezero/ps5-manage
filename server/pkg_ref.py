"""What a PKG is, according to its own header, and what a refusal means.

Ported from ps5upload: the container header fields and the patch/DLC bits
(`engine/crates/ps5upload-pkg/src/lib.rs`, `kind.rs`) and the wording for the
codes Sony's installer answers with (`payload/installer/hints.c`,
`payload/include/sceAppInstUtil.h`). Nothing here opens a file: the caller
passes a `read(offset, length) -> bytes` callable, so the same code reads a local
file, a NAS range request, or whatever the console is holding.

A PS5 package is read in three layers:

- `\\x7FFIH` (finalized image): the header at 0, its container at the offset
  stored at 0x58; the container's `content_type` (0x74) and `content_flags`
  (0x78) hold the "this is an update" bit;
- `\\x7FCNT`: a PS4 container, or the container inside an FIH;
- `\\x7FLIH`: an update that carries only the blocks its patch changed. Its FIH
  block describes the *whole patched package*, so the container offset inside
  that FIH points into a virtual 200 GB image and must never be used to read
  this file: the LIH header's own container offset (0x30) is the real one.

Classifying before an install is what keeps a patch from being offered before
its base game, which Sony's installer answers by accepting the package and
writing nothing.
"""
import re

MAGIC_CNT = b'\x7fCNT'
MAGIC_FIH = b'\x7fFIH'
MAGIC_LIH = b'\x7fLIH'

FIH_HEADER = 0x100
CNT_HEADER = 0x100
LIH_HEADER = 0x50

CONTENT_ID_AT = 0x40
CONTENT_ID_LEN = 36
ENTRY_COUNT_AT = 0x10
CONTENT_TYPE_AT = 0x74
CONTENT_FLAGS_AT = 0x78
FIH_SIGNED_AT = 5
FIH_CNT_OFFSET_AT = 0x58
LIH_FIH_OFFSET_AT = 0x20
LIH_CNT_OFFSET_AT = 0x30

# The container's patch bits: 0x40000000 a later update, 0x00100000 the first one.
PATCH_FLAG_MASK = 0x40100000
# 0x1E is a PS4 delta patch; 0x1B/0x1C are PS4 add-ons, 0x21 a PS5 one.
DLC_CONTENT_TYPES = (0x1B, 0x1C, 0x21)
PATCH_CONTENT_TYPES = (0x1E,)

KIND_BASE = 'base'
KIND_PATCH = 'patch'
KIND_DLC = 'dlc'
KIND_UNKNOWN = 'unknown'

KIND_LABELS = {KIND_BASE: '本体', KIND_PATCH: '更新补丁', KIND_DLC: '追加内容', KIND_UNKNOWN: '安装包'}

_TITLE = re.compile(r'[A-Z]{4}\d{5}\Z')


class PkgError(ValueError):
    """The bytes are not a package this can describe."""


def _be32(buf, at):
    if len(buf) < at + 4:
        raise PkgError('安装包的头部被截断')
    return int.from_bytes(buf[at:at + 4], 'big')


def _le64(buf, at):
    if len(buf) < at + 8:
        raise PkgError('安装包的头部被截断')
    return int.from_bytes(buf[at:at + 8], 'little')


def _text(buf, at, length):
    raw = buf[at:at + length]
    return raw.split(b'\x00', 1)[0].decode('ascii', 'replace').strip()


def _title_of(content_id):
    """The title a content id names: `EP1004-PPSA38500_00-NAME` -> `PPSA38500`."""
    parts = (content_id or '').split('-')
    if len(parts) >= 2:
        title = parts[1].split('_', 1)[0]
        if _TITLE.fullmatch(title):
            return title
    return ''


def _kind_of(content_type, content_flags, platform):
    if content_type in DLC_CONTENT_TYPES:
        return KIND_DLC
    if content_type in PATCH_CONTENT_TYPES or content_flags & PATCH_FLAG_MASK:
        return KIND_PATCH
    if platform == 'PS5' and content_type in (0x20, 0x26):
        return KIND_BASE
    return KIND_UNKNOWN


def read_ref(read, size=None):
    """Describe the package `read` reaches.

    `read(offset, length)` returns bytes (fewer when the source is short) and
    `size` is the package's length when known, so an offset that cannot be in
    it is refused instead of read past the end.
    """
    head = read(0, 4) or b''
    if len(head) < 4:
        raise PkgError('安装包的头部不足 4 字节，不是有效的 PKG')
    if head == MAGIC_LIH:
        return _read_lih(read, size)
    if head == MAGIC_FIH:
        return _read_fih(read, 0, size)
    if head == MAGIC_CNT:
        return _read_cnt(read, 0, size, 'PS4', 'cnt')
    raise PkgError('不是有效的 PKG 文件（头部不是 CNT / FIH / LIH）。'
                   'macOS 在共享盘上写出的 ._ 伴生文件也会以 .pkg 结尾，请选另一个同名的大文件')


def _read_fih(read, base, size):
    header = read(base, FIH_HEADER) or b''
    if len(header) < FIH_HEADER:
        raise PkgError('安装包的 FIH 头部被截断')
    container_at = _le64(header, FIH_CNT_OFFSET_AT)
    return _read_cnt(read, container_at, size, 'PS5', 'fih',
                     signed=header[FIH_SIGNED_AT] == 0)


def _read_lih(read, size):
    header = read(0, LIH_HEADER) or b''
    if len(header) < LIH_HEADER:
        raise PkgError('安装包的 LIH 头部被截断')
    container_at = _le64(header, LIH_CNT_OFFSET_AT)
    fih_at = _le64(header, LIH_FIH_OFFSET_AT)
    signed = None
    if fih_at and (size is None or fih_at + FIH_HEADER <= size):
        inner = read(fih_at, FIH_HEADER) or b''
        if len(inner) >= FIH_HEADER and inner[:4] == MAGIC_FIH:
            signed = inner[FIH_SIGNED_AT] == 0
    # `container_at` comes from the LIH header, not from the inner FIH: that one
    # describes the patched package as a whole and points past this file.
    return _read_cnt(read, container_at, size, 'PS5', 'lih', signed=signed)


def _read_cnt(read, at, size, platform, fmt, signed=None):
    if size is not None and (at < 0 or at + CNT_HEADER > size):
        raise PkgError('安装包里的容器位置超出文件范围')
    container = read(at, CNT_HEADER) or b''
    if len(container) < CNT_HEADER:
        raise PkgError('安装包的容器头部被截断')
    if container[:4] != MAGIC_CNT:
        raise PkgError('安装包的容器不是 CNT')
    ref = {'format': fmt, 'platform': platform, 'signed': signed,
           'content_id': _text(container, CONTENT_ID_AT, CONTENT_ID_LEN),
           'entry_count': _be32(container, ENTRY_COUNT_AT),
           'content_type': None, 'content_flags': None, 'kind': KIND_UNKNOWN}
    ref['title_id'] = _title_of(ref['content_id'])
    ref['content_type'] = _be32(container, CONTENT_TYPE_AT)
    ref['content_flags'] = _be32(container, CONTENT_FLAGS_AT)
    ref['kind'] = KIND_PATCH if fmt == 'lih' else _kind_of(ref['content_type'], ref['content_flags'], platform)
    return ref


def kind_label(ref):
    """The Chinese name for what the package is, for a message or a list."""
    return KIND_LABELS.get((ref or {}).get('kind'), KIND_LABELS[KIND_UNKNOWN])


def needs_base(ref):
    """Whether this package is only meaningful over an already installed title."""
    return bool(ref) and ref.get('kind') in (KIND_PATCH, KIND_DLC) and bool(ref.get('title_id'))


def base_missing(ref, titles):
    """Whether the base game this package belongs to is absent from `titles`.

    `titles` is what the console reports it has (see GameServices.installed);
    an empty or unavailable list must be passed as None, not as [], because
    "could not read the list" is not "nothing is installed".
    """
    if not needs_base(ref) or titles is None:
        return False
    return ref['title_id'] not in {str(t.get('title') or '') for t in titles if isinstance(t, dict)}


# ---------------------------------------------------------------- Sony codes --

# Facility 0x80A3 is sceAppInstUtil (the installer), 0x80B2 the download and
# install pipeline behind it (BGFT/PlayGo). The two are told apart so a message
# says which half refused.
_FACILITIES = {
    0x80A3: '主机系统安装器',
    0x80B2: '主机的下载/安装管线',
}

# SCE_APP_INSTALLER_ERROR_* (payload/include/sceAppInstUtil.h) and the installer
# hints ps5upload puts under them (payload/installer/hints.c).
_INSTALLER_HINTS = {
    0x80A30002: '主机存储空间不足',
    0x80A30004: '主机上没有安装这个补丁对应的本体，请先安装本体',
    0x80A30008: '安装包损坏，或者主机不接受它的类型',
    0x80A30009: '主机不接受这个安装包的内容类型',
    0x80A3000A: '主机上没有安装这个补丁对应的本体，请先安装本体',
    0x80A3000C: '游戏正在运行，请先完全退出游戏再安装',
    0x80A3000D: '主机固件低于这个安装包要求的版本',
    0x80A3000F: '这个补丁属于另一个游戏（内容 ID 与已安装的本体不一致）',
    0x80A30011: '已安装的本体版本与这个补丁不匹配',
    0x80A30017: '这个追加内容需要先安装它依赖的本体',
    0x80A30019: '补丁包无效或已损坏',
}

# Codes documented in ps5upload's client and FAQ. Some meanings depend on the route.
_PIPELINE_HINTS = {
    0x80B21104: '主机不接受这个包：可能是安装位置那块盘空间不足，'
                '也可能是这个包与当前固件不兼容（用了更新的工具打包，或者不是 fake 签名）',
    0x80B21106: '主机拒收：文件名与包内的内容对不上',
    0x80B2116F: '主机把这个包当成了补丁而拒收（ps5upload 实测是安装请求的尾字段没有清零）',
    0x80B2150F: '主机把这个包当成了补丁而拒收（0x80B2116F 在 5.10 固件上的等价码）',
}

_HINTS = dict(_INSTALLER_HINTS)
_HINTS.update(_PIPELINE_HINTS)


def parse_code(text):
    """Parse a hexadecimal or decimal error code."""
    if isinstance(text, int) and not isinstance(text, bool):
        return text & 0xFFFFFFFF
    value = str(text or '').strip()
    if not value:
        return None
    try:
        if value[:2].lower() == '0x':
            return int(value, 16) & 0xFFFFFFFF
        if value.isdigit():
            return int(value, 10) & 0xFFFFFFFF
        if all(ch in '0123456789abcdefABCDEF' for ch in value) and len(value) >= 6:
            return int(value, 16) & 0xFFFFFFFF
    except ValueError:
        return None
    return None


def refusal_text(code):
    """A one-line reason for a code, or '' when the text is not a code at all."""
    value = parse_code(code)
    if value is None:
        return ''
    shown = '0x%08X' % value
    facility = _FACILITIES.get(value >> 16)
    hint = _HINTS.get(value)
    if hint:
        return f'主机拒收（{shown}，{facility}）：{hint}' if facility else f'主机拒收（{shown}）：{hint}'
    label = f'{shown}，{facility}' if facility else shown
    return f'主机报告安装失败（{label}）：这个码没有公开含义可供确认'
