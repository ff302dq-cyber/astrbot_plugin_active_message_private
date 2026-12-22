"""对话框里换模型用的小工具：取模型清单、按序号或名字挑模型、排版清单。
话费小账本和主动消息插件各放一份，内容相同，改的时候两边一起改。"""
import re
import time

RESET_WORDS = {"默认", "恢复默认", "取消", "default"}
_CACHE_SECONDS = 300
_cache = {}


class ModelListError(Exception):
    """拿不到模型清单"""


def _clean(names):
    """去空行、去重，保持原来的顺序"""
    return list(dict.fromkeys(n for n in (str(x).strip() for x in names or []) if n))


async def list_models(provider, allowed=""):
    """后台填了可选模型清单就用清单，否则向当前提供商查询全部模型"""
    fixed = _clean(str(allowed or "").splitlines())
    if fixed:
        return fixed
    if not provider:
        raise ModelListError("没有可用的模型提供商")
    now = time.time()
    # 缓存几分钟，让刚看到的序号和接着发来的序号对得上
    hit = _cache.get(id(provider))
    if hit and hit[0] is provider and now - hit[1] < _CACHE_SECONDS:
        return hit[2]
    try:
        models = _clean(await provider.get_models())
    except Exception as e:
        raise ModelListError(str(e)) from e
    if not models:
        raise ModelListError("提供商返回的模型清单是空的")
    _cache[id(provider)] = (provider, now, models)
    return models


def pick_model(text, models):
    """返回 (选中的模型或 None, 候选)。认序号、完整名字、唯一匹配的一部分名字"""
    text = text.strip()
    if text in models:
        return text, []
    if re.fullmatch(r"[0-9]+", text):
        i = int(text)
        return (models[i - 1], []) if 1 <= i <= len(models) else (None, [])
    low = text.lower()
    same = [m for m in models if m.lower() == low]
    found = same or [m for m in models if low in m.lower()]
    return (found[0], []) if len(found) == 1 else (None, found)


def model_pages(models, current="", per_page=50):
    """把清单分成几段，避免一条消息太长"""
    lines = [f"{i}. {m}{'（使用中）' if m == current else ''}" for i, m in enumerate(models, 1)]
    return ["\n".join(lines[i:i + per_page]) for i in range(0, len(lines), per_page)]


def miss_text(text, found, models):
    """没挑中时的提示"""
    if not found:
        return f"【系统提示】没找到模型“{text}”，序号或名字要和模型清单里的对得上。"
    lines = [f"{models.index(m) + 1}. {m}" for m in found[:20]]
    if len(found) > 20:
        lines.append(f"还有 {len(found) - 20} 个没列出来")
    return f"【系统提示】有 {len(found)} 个模型都带“{text}”，发序号选一个吧：\n" + "\n".join(lines)


def command_arg(message, *names):
    """取指令后面的全部内容，模型名里有空格也不会丢"""
    text = (message or "").strip()
    for name in names:
        i = text.find(name)
        if i >= 0:
            return " ".join(text[i + len(name):].split())
    return ""
