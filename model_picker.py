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


def _bare(name):
    """去掉开头的 [按次] 这类标签，方便和账本里的名字对上"""
    return re.sub(r"^(?:\s*[\[【][^\]】]*[\]】])+\s*", "", name).strip().lower()


def parse_price_list(text):
    """读后台的可选模型清单，返回 [(模型名, 单价或空)]。
    可以写“模型名 单价”，也可以直接粘贴账本价目表里的 "模型名": 单价,"""
    items = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        pairs = re.findall(r'"([^"]+)"\s*:\s*([0-9]+(?:\.[0-9]+)?)', line)
        if not pairs:
            if line.endswith("{") or line.startswith("}"):
                continue
            line = line.rstrip(",，").strip()
            m = re.fullmatch(r"(.+?)(?:[\"：]\s*:?|:?\s)\s*[￥¥]?([0-9]+(?:\.[0-9]+)?)(?:\s*元)?(?:\s*/\s*次)?", line)
            pairs = [m.groups() if m else (line, "")]
        for name, price in pairs:
            name = name.strip(" \t\",，:：")
            if name:
                items[name] = price
    return list(items.items())


async def _provider_models(provider):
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


def _real_name(name, real):
    """清单里的名字对应提供商的哪个模型：先找一模一样的，再忽略标签找，优先 [按次]"""
    if name in real:
        return name
    same = [m for m in real if _bare(m) == _bare(name)]
    return next((m for m in same if "按次" in m), same[0] if same else None)


async def list_models(provider, allowed=""):
    """返回 (可选模型, {模型: 单价}, 提供商那边找不到的名字)。
    后台没填清单时可选提供商的全部模型，也就没有单价"""
    real = await _provider_models(provider)
    items = parse_price_list(allowed)
    if not items:
        return real, {}, []
    models, prices, missing = [], {}, []
    for name, price in items:
        m = _real_name(name, real)
        if not m:
            missing.append(name)
            continue
        if m not in models:
            models.append(m)
        if price:
            prices[m] = price
    if not models:
        raise ModelListError(f"清单里的模型在提供商那边一个都没找到: {missing}")
    return models, prices, missing


def with_price(model, prices):
    return f"{model}  ￥{prices[model]}/次" if model in prices else model


def cost_text(model, prices):
    return f"每次 ￥{prices[model]}" if model in prices else "按这个模型的单价扣费"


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


def model_pages(models, prices, current="", per_page=50):
    """把清单分成几段，避免一条消息太长"""
    lines = [f"{i}. {with_price(m, prices)}{'（使用中）' if m == current else ''}"
             for i, m in enumerate(models, 1)]
    return ["\n".join(lines[i:i + per_page]) for i in range(0, len(lines), per_page)]


def miss_text(text, found, models, prices):
    """没挑中时的提示"""
    if not found:
        return f"【系统提示】没找到模型“{text}”，序号或名字要和模型清单里的对得上。"
    lines = [f"{models.index(m) + 1}. {with_price(m, prices)}" for m in found[:20]]
    if len(found) > 20:
        lines.append(f"还有 {len(found) - 20} 个没列出来")
    return f"【系统提示】有 {len(found)} 个模型都带“{text}”，发序号选一个吧：\n" + "\n".join(lines)


def command_arg(message, name):
    """取指令后面的全部内容，不分大小写，模型名里有空格也不会丢"""
    parts = re.split(re.escape(name), message or "", maxsplit=1, flags=re.IGNORECASE)
    return " ".join(parts[1].split()) if len(parts) == 2 else ""
