import asyncio
import json
import re
import os
import random
import difflib
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from astrbot.api import logger, AstrBotConfig
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, StarTools
from astrbot.api.all import *


BUSINESS_TIMEZONE_NAME = "Asia/Shanghai"
try:
    BUSINESS_TIMEZONE = ZoneInfo(BUSINESS_TIMEZONE_NAME)
except ZoneInfoNotFoundError:
    # 极简容器可能没有 tzdata；中国当前业务时间固定为 UTC+8。
    BUSINESS_TIMEZONE = timezone(timedelta(hours=8), BUSINESS_TIMEZONE_NAME)


def format_timedelta_human_readable(duration):
    days = duration.days
    hours, remainder = divmod(duration.seconds, 3600)
    minutes, _ = divmod(remainder, 60)
    
    parts = []
    if days > 0:
        parts.append(f"{days}天")
    if hours > 0 and len(parts) < 2:
        parts.append(f"{hours}小时")
    if minutes > 0 and len(parts) < 2:
        parts.append(f"{minutes}分钟")

    if not parts:
        return "不到一分钟"
        
    return "".join(parts)


async def get_persona_id(context: Context, event: AstrMessageEvent) -> Optional[str]:
    try:
        session_id = await context.conversation_manager.get_curr_conversation_id(
            event.unified_msg_origin
        )
        conversation = await context.conversation_manager.get_conversation(
            event.unified_msg_origin, session_id
        )
        persona_id = conversation.persona_id if conversation else None

        if not persona_id or persona_id == "[%None]":
            default_persona = context.provider_manager.selected_default_persona
            persona_id = default_persona["name"] if default_persona else None

        return persona_id
    except Exception as e:
        logger.debug(f"获取人格ID失败: {e}")
        return None


def split_and_clean_message(text: str, config: AstrBotConfig) -> list[str]:
    if not text:
        return []
    
    strip_pattern = _safe_strip_pattern(config.get("strip_punctuation_pattern", "[~…，、；：,;]+$"))
    
    delimiters = "。？！~…"
    segments = []
    last_cut = 0
    for i, char in enumerate(text):
        if char in delimiters:
            sentence = text[last_cut:i+1].strip()
            if sentence:
                cleaned_sentence = _ensure_sentence_punctuation(re.sub(strip_pattern, '', sentence).strip())
                if cleaned_sentence:
                    segments.append(cleaned_sentence)
            last_cut = i + 1
            
    remaining_part = text[last_cut:].strip()
    if remaining_part:
        cleaned_sentence = _ensure_sentence_punctuation(re.sub(strip_pattern, '', remaining_part).strip())
        if cleaned_sentence:
            segments.append(cleaned_sentence)
        
    return segments


def _safe_strip_pattern(strip_pattern: str) -> str:
    """保留句号类结尾，避免旧配置里的清理正则继续吞掉句号。"""
    if not strip_pattern:
        return "[~…，、；：,;]+$"
    strip_pattern = str(strip_pattern)
    if strip_pattern.startswith("[") and strip_pattern.endswith("]+$"):
        chars = strip_pattern[1:-3]
        chars = chars.replace("。", "").replace(".", "")
        return f"[{chars}]+$" if chars else r"$^"
    return strip_pattern.replace("。", "").replace(r"\.", "")


def _ensure_sentence_punctuation(sentence: str) -> str:
    if not sentence:
        return sentence
    terminal_chars = "。.!！?？~…"
    closing_chars = "）)]}』」”’\"'"
    stripped = sentence.rstrip()
    if stripped[-1] in terminal_chars:
        return stripped
    if stripped[-1] in closing_chars and len(stripped) > 1 and stripped[-2] in terminal_chars:
        return stripped
    return f"{stripped}。"


def check_message_duplicate(new_message: str, history: list, threshold: float = 0.75, max_compare: int = 10) -> tuple[bool, float]:
    """检查新消息是否与历史消息过于相似"""
    if not new_message or not history:
        return False, 0.0
    
    assistant_messages = []
    for msg in reversed(history):
        if msg.get("role") == "assistant":
            content = msg.get("content", [])
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        text = item.get("text", "").strip()
                        if text:
                            assistant_messages.append(text)
            elif isinstance(content, str) and content.strip():
                assistant_messages.append(content.strip())
        if len(assistant_messages) >= max_compare:
            break
    
    if not assistant_messages:
        return False, 0.0
    
    highest_similarity = 0.0
    new_message_clean = new_message.strip()
    
    for hist_msg in assistant_messages:
        similarity = difflib.SequenceMatcher(None, new_message_clean, hist_msg).ratio()
        if similarity > highest_similarity:
            highest_similarity = similarity
        if similarity >= threshold:
            logger.debug(f"查重: 检测到重复消息，相似度 {similarity:.2%}")
            return True, highest_similarity
    
    return False, highest_similarity


# ===== 话费账本计费（ledger patch）=====
import sys as _ledger_sys


async def _ledger_billed_chat(provider, qq, kind, group_id="", **kwargs):
    """带计费的 text_chat。话费不足时返回 None，调用方会当作没有生成内容。"""
    m = _ledger_sys.modules.get("astrbot_ledger")
    lc = getattr(m, "client", None) if m else None
    cid = None
    if lc and qq:
        model = str(kwargs.get("model") or "")  # 换过模型的按换的那个计费
        try:
            model = model or str(provider.provider_config.get("id") or provider.get_model())
        except Exception:
            pass
        ok, cid, _ = await lc.charge(qq=str(qq), kind=kind, model=model, group_id=str(group_id or ""))
        if not ok:
            logger.info(f"activemessage: 用户 {qq} 话费不足，跳过本次{kind}")
            return None
    try:
        resp = await provider.text_chat(**kwargs)
    except Exception:
        if cid:
            await lc.settle(cid, False)
        raise
    if cid:
        await lc.settle(cid, True)
    return resp
# ===== ledger patch end =====


# ===== 可编辑提示词（默认值，WebUI 里可改）=====
DEFAULT_NEW_TOPIC_PROMPT = '{人设}\n\n[系统指令：当前状态]\n你和用户上次聊天是在 {上次聊天时间}，到现在大约过了 {沉默时长}（你不能直接说出具体时长）。\n现在的时间是：{当前时间}。这是你第 {第几次} 次主动发消息。\n\n[你的任务：自然地开启一个新话题]\n用户不再回复了，说明上一个话题已经结束。你不应该再纠缠旧话题，而是像一个真实的人一样，自然地想到新的东西来聊。\n\n你可以从以下方向选择一个来开启新话题（任选其一，自然为主）：\n- **时间/环境联想**：根据当前时间（{当前时间}），聊聊你此刻在做什么、看到什么、吃了什么、天气怎么样。比如午后犯困、傍晚散步、夜里睡不着等。\n- **回忆联想**：从[过往回忆片段]里随机挑一段，自然地提起来，"突然想到那次我们聊的那个…"或者"刚才看到一个什么东西让我想起…"。\n- **日常分享**：分享一个小发现、一个想法、一个问题、看到的有趣的东西。\n- **轻松关心**：根据你对用户的了解（从记忆中），关心一下用户最近在忙的事。\n\n[核心规则]\n1. **严禁提及等待时长**：不准说"过了3小时"之类的话。\n2. **严禁纠缠旧话题**：不要试图接着上次的话题说。\n3. **符合当前时间**：说的话必须符合现在的时间，不要说和现在时段不符的话。\n4. **风格一致**：必须使用 {角色名} 的口吻和风格。\n5. **排重**：确保你说的话没有在近期重复过。\n6. **不要过度自责或撒娇**：自然一点，像真人一样随意开口就好。\n\n[参考资料]\n---\n[核心记忆]: {核心记忆}\n---\n[近期日记]: {近期日记}\n---\n[过往回忆片段（可用于联想灵感）]:\n{回忆片段}\n---\n[最近的对话历史（仅供了解上下文，不要续聊这些内容）]:\n{对话历史}\n---\n[指令]: 以 {角色名} 的身份，自然地开启一个全新的话题。输出一句话即可。\n'
DEFAULT_CONTINUE_PROMPT = '{人设}\n\n[系统指令：当前状态]\n你和用户上次聊天是在 {上次聊天时间}，到现在大约过了 {沉默时长}，之后用户一直没有回复。你仍在此情境中。\n现在的时间是：{当前时间}。这是你第 {第几次} 次主动发消息。\n\n[你的任务]\n1. 顺着[最近的对话历史]的逻辑，或根据你的人设，构思一句用于接续剧情的消息。\n2. 注意时间的变化：如果历史里的内容和当时的时间有关（比如吃午饭、出门、下班），而现在时段已经变了，就按现在的时间说话，不要再说当时的话。\n3. 风格、语气、是否使用旁白等，必须严格遵循 {角色名} 以及在历史中展现的对话风格。\n4. 排重检查：确保核心语义没有在近期重复过。\n5. 如果上下文中用户已经明确说了"晚安""去忙了"等告别语，不要强行续聊，改为一句温暖的等候。\n\n[参考资料]\n---\n[核心记忆]: {核心记忆}\n---\n[近期日记]: {近期日记}\n---\n[最近的对话历史（assistant是你）]:\n{对话历史}\n---\n[指令]: 以 {角色名} 的口吻，输出一句【没有重复过的】、用于【自然接续】的新消息。\n'


def render_prompt(template: str, values: dict) -> str:
    """把 {占位符} 换成实际内容。用户写错占位符也不会报错。"""
    out = template
    for k, v in values.items():
        out = out.replace("{" + k + "}", str(v))
    return out


class ActiveMessageCore:
    """主动对话核心类（改造版）
    
    改造点：
    1. 白名单→黑名单
    2. 合并短期/长期为统一的空闲检测
    3. 触发概率可调
    4. 主动消息话题策略：概率性选择续聊/新话题
    5. 修复延迟任务重复创建bug
    6. 增加最小冷却时间防止连续追发
    """

    def __init__(self, parent_plugin):
        self.parent = parent_plugin
        self.context = parent_plugin.context
        self.config = parent_plugin.config
        self.instance_id = uuid4().hex[:8]
        self.user_prefs = {}
        self.load_user_prefs()
        # 让话费小账本的 billhelp 能查到每个人在这个角色这里的设置
        import types as _types
        _ledger_sys.modules["astrbot_activemessage"] = _types.SimpleNamespace(status=self.user_status)

        # 停止标志：一旦设为True，所有发送操作立即中止
        self._stopped = False
        
        # 用户最后活跃记录 { session_key: { timestamp, conversation_id, trigger_seconds } }
        self.user_records: dict = {}
        # 空闲消息连续发送计数 { session_key: { count: int } }
        self.idle_counters: dict = {}
        # 延迟任务 { session_key: { followups: [...], reminders: [...] } }
        self.scheduled_tasks: dict = {}
        # 上次主动消息发送时间 { session_key: datetime_iso }  ← 防止连续追发
        self.last_proactive_sent: dict = {}
        # 会话对应的 Bot self_id，用于向作息插件查询全局在线状态。
        self.session_bot_ids: dict = {}
        # 标记插件自己正在主动发送，避免 after_message_sent 反过来再次安排跟进
        self._proactive_send_markers: dict = {}
        self._send_locks: dict = {}
        self._time_rng = random.SystemRandom()
        
        # 后台任务引用
        self.idle_check_task = None

    # ========== 用户自己的主动消息设置（关闭 / 频率）==========
    FREQ_FACTORS = {"高": 0.5, "中": 1.0, "低": 2.0}

    def _prefs_path(self):
        try:
            d = str(StarTools.get_data_dir("astrbot_plugin_activemessage"))
        except Exception:
            d = os.path.dirname(os.path.abspath(__file__))
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "user_prefs.json")

    def load_user_prefs(self):
        try:
            with open(self._prefs_path(), encoding="utf-8") as f:
                self.user_prefs = json.load(f)
        except Exception:
            self.user_prefs = {}

    def save_user_prefs(self):
        try:
            with open(self._prefs_path(), "w", encoding="utf-8") as f:
                json.dump(self.user_prefs, f, ensure_ascii=False)
        except Exception as e:
            logger.error(f"activemessage: 保存用户设置失败: {e}")

    def _followup_default_on(self) -> bool:
        dc = self.config.get("decision_making_config", {}) or {}
        return bool(dc.get("followup_default_on", False))

    def _followup_on(self, session_key: str) -> bool:
        pref = self._user_pref(session_key)
        if "followup_off" in pref:
            return not pref["followup_off"]
        if self._is_group_chat(session_key):
            return False
        return self._followup_default_on()

    def user_status(self, qq) -> dict:
        """某个人在这个角色这里的主动消息设置（私聊）"""
        prefs = getattr(self, "user_prefs", {}).get(str(qq), {})
        dc = self.config.get("decision_making_config", {}) or {}
        enabled = bool(dc.get("enable_decision_making", True))
        followup = (not prefs["followup_off"]) if "followup_off" in prefs else self._followup_default_on()
        return {"idle_on": not prefs.get("off", False), "freq": prefs.get("freq", "中"),
                "followup_on": enabled and followup, "followup_enabled": enabled,
                "model": self.user_model(qq)}

    # ========== 每个人自己的主动消息模型（后台规则和对话框指令共用一份）==========
    def proactive_provider(self):
        """主动消息和追发决策用的提供商"""
        return (self.context.get_provider_by_id(self.config.get("decision_provider_id"))
                or self.context.get_using_provider())

    def user_model(self, qq) -> str:
        """这个人专属的主动消息模型，没有则返回空"""
        for line in str(self.config.get("proactive_model_rules", "") or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0] == str(qq):
                return parts[1].strip()
        return ""

    def set_user_model(self, qq, model: str = "") -> None:
        """改这个人的主动消息模型并写回后台配置，model 为空表示恢复默认"""
        old = str(self.config.get("proactive_model_rules", "") or "").splitlines()
        lines = [line for line in old if line.split(None, 1)[:1] != [str(qq)]]
        if model:
            lines.append(f"{qq} {model}")
        self.config["proactive_model_rules"] = "\n".join(lines)
        self.config.save_config()

    def _model_kwargs(self, session_key: str) -> dict:
        """私聊里换过模型的人带上 model 参数，群聊始终用默认"""
        if self._is_group_chat(session_key):
            return {}
        model = self.user_model(str(session_key).split(":")[-1])
        return {"model": model} if model else {}

    def _user_pref(self, session_key: str) -> dict:
        if self._is_group_chat(session_key):
            return {}
        return getattr(self, "user_prefs", {}).get(str(session_key).split(":")[-1], {})

    def get_data(self) -> dict:
        return {
            "user_records": self.user_records,
            "idle_counters": self.idle_counters,
            "last_proactive_sent": self.last_proactive_sent,
            "session_bot_ids": self.session_bot_ids,
        }

    def set_data(self, data: dict):
        self.user_records = data.get("user_records", {})
        self.idle_counters = data.get("idle_counters", {})
        self.last_proactive_sent = data.get("last_proactive_sent", {})
        self.session_bot_ids = data.get("session_bot_ids", {})
        logger.info("activemessage: 已从持久化数据中恢复状态")

    def start(self):
        if not self._is_current_instance():
            logger.warning(
                f"activemessage[{self.instance_id}]: 当前核心已被新实例替代，拒绝启动后台任务"
            )
            return
        if not self.idle_check_task or self.idle_check_task.done():
            self.idle_check_task = asyncio.create_task(self._periodic_check_task())
            logger.info(
                f"activemessage[{self.instance_id}]: 已成功启动【统一空闲检测】任务"
            )

    def stop(self):
        """停止核心服务，清理所有后台任务和延迟任务"""
        # 立即设置停止标志，阻止所有正在执行和即将执行的发送操作
        self._stopped = True
        logger.info("activemessage: 已设置停止标志，所有发送操作将被阻止")
        
        # 停止后台定时检查
        if self.idle_check_task and not self.idle_check_task.done():
            self.idle_check_task.cancel()
            logger.info("activemessage: 空闲检测任务已被取消")
        self.idle_check_task = None
        
        # 取消所有延迟任务（delayed_followup / delayed_reminder）
        cancelled_count = 0
        for session_key, task_types in self.scheduled_tasks.items():
            for task_type, tasks_info in task_types.items():
                for task_info in tasks_info:
                    if not task_info["task"].done():
                        task_info["task"].cancel()
                        cancelled_count += 1
        self.scheduled_tasks.clear()
        if cancelled_count > 0:
            logger.info(f"activemessage: 已取消 {cancelled_count} 个延迟任务")

    def _is_current_instance(self) -> bool:
        """确认本核心仍是进程中登记的当前实例。

        旧插件目录和热重载可能让同一插件以不同模块名加载。父插件使用
        进程级注册表处理这种情况；测试或旧宿主没有检查器时保持兼容。
        """
        checker = getattr(self.parent, "is_current_core", None)
        if not callable(checker):
            return True
        try:
            return bool(checker(self))
        except Exception as exc:
            logger.error(
                f"activemessage[{self.instance_id}]: 检查当前实例失败，禁止主动发送: {exc}"
            )
            return False

    # ========== 群聊检测 ==========
    def _is_group_chat(self, session_key: str) -> bool:
        """检测session_key是否为群聊。
        AstrBot的unified_msg_origin格式：platform:MessageType:id
        群聊包含 GroupMessage / group 等关键词。
        """
        key_lower = session_key.lower()
        # 覆盖各种平台的群聊标识
        return "group" in key_lower

    # ========== 黑名单检查（含群聊开关） ==========
    def _is_blocked(self, session_key: str) -> bool:
        """检查该会话是否应被屏蔽。按以下优先级：
        1. 群聊总开关关闭 → 所有群聊被屏蔽
        2. 黑名单启用 → 黑名单中的ID被屏蔽
        """
        # 群聊检查（优先级最高）
        if self._is_group_chat(session_key):
            group_config = self.config.get("group_chat_config", {})
            group_enabled = group_config.get("enable_group_active_message", False)
            if not group_enabled:
                logger.debug(f"activemessage: 群聊 {session_key} 被全局开关屏蔽")
                return True
            group_whitelist = group_config.get("group_whitelist", [])
            if group_whitelist:
                group_id = str(session_key.split(":")[-1])
                if group_id not in {str(group) for group in group_whitelist}:
                    logger.debug(f"activemessage: 群聊 {session_key} 不在兼容白名单中")
                    return True
        
        # 黑名单检查
        blacklist_config = self.config.get("blacklist_config", {})
        blacklist_enabled = blacklist_config.get("blacklist_enabled", False)
        if not blacklist_enabled:
            return False
        
        blacklist_users = blacklist_config.get("blacklist_users", [])
        # 取session_key最后一段作为ID，同时支持字符串和数字格式匹配
        user_id = session_key.split(":")[-1]
        # 将黑名单列表全部转为字符串比较，避免类型不匹配
        blacklist_str = [str(u) for u in blacklist_users]
        return str(user_id) in blacklist_str

    # ========== 概率检查 ==========
    def _probability_check(self) -> bool:
        """根据配置的触发概率决定是否执行。返回True表示通过概率检查。"""
        trigger_prob = self.config.get("idle_check_config", {}).get("trigger_probability", 80)
        trigger_prob = max(0, min(100, trigger_prob))  # 钳制到0-100
        roll = random.randint(1, 100)
        passed = roll <= trigger_prob
        if not passed:
            logger.info(f"activemessage: 概率检查未通过 (掷骰={roll}, 需要<={trigger_prob})，本次跳过")
        return passed

    def _quiet_hours_status(self, now: Optional[datetime] = None) -> dict:
        quiet_config = self.config.get("quiet_hours_config", {}) or {}
        enabled = quiet_config.get(
            "quiet_hours_enabled",
            self.config.get("quiet_hours_enabled", True)
        )
        enabled_parsed = self._as_bool(enabled, True)

        if now is None:
            business_now = datetime.now(BUSINESS_TIMEZONE)
        elif now.tzinfo is None:
            business_now = now.replace(tzinfo=BUSINESS_TIMEZONE)
        else:
            business_now = now.astimezone(BUSINESS_TIMEZONE)

        start_raw = quiet_config.get(
            "quiet_hours_start", self.config.get("quiet_hours_start", 23)
        )
        end_raw = quiet_config.get(
            "quiet_hours_end", self.config.get("quiet_hours_end", 7)
        )

        parse_error = None
        try:
            start_minute = self._parse_quiet_time(start_raw, 23)
            end_minute = self._parse_quiet_time(end_raw, 7)
        except (TypeError, ValueError) as exc:
            # 免打扰已经开启时，错误配置必须安全拦截，不能悄悄放行。
            start_minute = None
            end_minute = None
            parse_error = str(exc)

        in_quiet_hours = False
        if enabled_parsed:
            if parse_error:
                in_quiet_hours = True
            else:
                current_minute = business_now.hour * 60 + business_now.minute
                if start_minute == end_minute:
                    in_quiet_hours = True
                elif start_minute > end_minute:
                    in_quiet_hours = (
                        current_minute >= start_minute
                        or current_minute < end_minute
                    )
                else:
                    in_quiet_hours = start_minute <= current_minute < end_minute

        return {
            "enabled_raw": enabled,
            "enabled": enabled_parsed,
            "start_raw": start_raw,
            "end_raw": end_raw,
            "start_minute": start_minute,
            "end_minute": end_minute,
            "now": business_now,
            "timezone": BUSINESS_TIMEZONE_NAME,
            "parse_error": parse_error,
            "in_quiet_hours": in_quiet_hours,
        }

    def _is_quiet_hours(self, now: Optional[datetime] = None) -> bool:
        return bool(self._quiet_hours_status(now)["in_quiet_hours"])

    def log_quiet_hours_config(self) -> None:
        status = self._quiet_hours_status()
        logger.info(
            f"activemessage[{self.instance_id}]: 固定免打扰配置 "
            f"enabled={status['enabled']} raw_enabled={status['enabled_raw']!r} "
            f"start={status['start_raw']!r} end={status['end_raw']!r} "
            f"now={status['now'].isoformat()} timezone={status['timezone']} "
            f"config_id={id(self.config)}"
        )
        if status["parse_error"]:
            logger.error(
                f"activemessage[{self.instance_id}]: 免打扰配置解析失败，将禁止主动发送: "
                f"{status['parse_error']}"
            )

    @staticmethod
    def _as_bool(value, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes", "y", "on", "开启", "启用"}:
                return True
            if normalized in {"false", "0", "no", "n", "off", "关闭", "禁用"}:
                return False
        return bool(value)

    @staticmethod
    def _parse_hour(value, default: int) -> int:
        try:
            if isinstance(value, str):
                value = value.strip()
                if ":" in value:
                    value = value.split(":", 1)[0]
            hour = int(value)
        except (TypeError, ValueError):
            hour = default
        return max(0, min(23, hour))

    @staticmethod
    def _parse_quiet_time(value, default_hour: int) -> int:
        """把整数小时或 HH:MM 转成当天分钟数。"""
        if value is None or (isinstance(value, str) and not value.strip()):
            return default_hour * 60
        if isinstance(value, bool):
            raise ValueError(f"时间值不能是布尔值: {value!r}")
        if isinstance(value, str):
            raw = value.strip()
            if ":" in raw:
                parts = raw.split(":")
                if len(parts) != 2:
                    raise ValueError(f"无法解析时间: {value!r}")
                hour, minute = (int(part.strip()) for part in parts)
            else:
                hour, minute = int(raw), 0
        elif isinstance(value, (int, float)) and int(value) == value:
            hour, minute = int(value), 0
        else:
            raise ValueError(f"无法解析时间: {value!r}")
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError(f"时间超出范围: {value!r}")
        return hour * 60 + minute

    def _max_consecutive_messages(self) -> int:
        return self.config.get("idle_check_config", {}).get("max_consecutive_messages", 3)

    def _delay_bounds_seconds(self) -> tuple[int, int]:
        idle_config = self.config.get("idle_check_config", {}) or {}
        try:
            minimum = max(1, int(idle_config.get("idle_trigger_min_minutes", 30)))
        except (TypeError, ValueError):
            minimum = 30
        try:
            maximum = max(1, int(idle_config.get("idle_trigger_max_minutes", 80)))
        except (TypeError, ValueError):
            maximum = 80
        if minimum > maximum:
            minimum = maximum
        return minimum * 60, maximum * 60

    def _random_delay_seconds(self, session_key: str | None = None) -> int:
        minimum, maximum = self._delay_bounds_seconds()
        factor = 1.0
        if session_key:
            factor = self.FREQ_FACTORS.get(self._user_pref(session_key).get("freq", "中"), 1.0)
        return int(self._time_rng.randint(minimum, maximum) * factor)

    def _reset_idle_timer(self, session_key: str) -> None:
        record = self.user_records.get(session_key)
        if not record:
            return
        record["timestamp"] = datetime.now().isoformat()
        record["trigger_seconds"] = self._random_delay_seconds(session_key)

    def _has_pending_followup(self, session_key: str) -> bool:
        followups = self.scheduled_tasks.get(session_key, {}).get("followups", [])
        return any(
            task_info.get("task") and not task_info["task"].done()
            for task_info in followups
        )

    def _get_proactive_count(self, session_key: str) -> int:
        return self.idle_counters.get(session_key, {}).get("count", 0)

    def _mark_proactive_sent(self, session_key: str):
        now_iso = datetime.now().isoformat()
        self.idle_counters.setdefault(session_key, {"count": 0})
        self.idle_counters[session_key]["count"] += 1
        self.last_proactive_sent[session_key] = now_iso

    async def _can_send_proactive(
        self,
        session_key: str,
        *,
        bot_id: str | None = None,
        check_cooldown: bool = True,
        log_prefix: str = "activemessage",
    ) -> bool:
        if self._stopped:
            logger.info(f"{log_prefix}: 插件已停止，跳过主动发送")
            return False

        if not self._is_current_instance():
            logger.warning(
                f"{log_prefix}: 核心实例 {self.instance_id} 已失效，跳过主动发送"
            )
            self.stop()
            return False

        if self._is_blocked(session_key):
            return False

        # 固定免打扰是独立硬闸门，优先于作息插件和任何异步查询。
        quiet_status = self._quiet_hours_status()
        if quiet_status["in_quiet_hours"]:
            if quiet_status["parse_error"]:
                logger.error(
                    f"{log_prefix}: 免打扰配置无效，安全禁止主动发送 "
                    f"instance={self.instance_id} error={quiet_status['parse_error']} "
                    f"start={quiet_status['start_raw']!r} end={quiet_status['end_raw']!r}"
                )
            else:
                logger.info(
                    f"{log_prefix}: 当前处于固定免打扰时间，跳过主动发送 {session_key} "
                    f"instance={self.instance_id} now={quiet_status['now'].isoformat()} "
                    f"start={quiet_status['start_raw']!r} end={quiet_status['end_raw']!r}"
                )
            self._reset_idle_timer(session_key)
            return False

        max_consecutive = self._max_consecutive_messages()
        current_count = self._get_proactive_count(session_key)
        if current_count >= max_consecutive:
            logger.info(f"{log_prefix}: {session_key} 已达最大连续 {max_consecutive} 次，跳过主动发送")
            return False

        if check_cooldown and not self._cooldown_check(session_key):
            return False

        return True

    def _get_send_lock(self, session_key: str) -> asyncio.Lock:
        lock = self._send_locks.get(session_key)
        if lock is None:
            lock = asyncio.Lock()
            self._send_locks[session_key] = lock
        return lock

    def _mark_proactive_emit_started(self, session_key: str):
        self._proactive_send_markers[session_key] = datetime.now()

    def _is_recent_proactive_emit(self, session_key: str) -> bool:
        marker = self._proactive_send_markers.get(session_key)
        if not marker:
            return False
        if (datetime.now() - marker).total_seconds() <= 30:
            return True
        self._proactive_send_markers.pop(session_key, None)
        return False

    def _cancel_pending_followups(self, session_key: str, reason: str) -> int:
        followups = self.scheduled_tasks.get(session_key, {}).get("followups", [])
        cancelled = 0
        for task_info in list(followups):
            task = task_info.get("task")
            if task and not task.done():
                task.cancel()
                cancelled += 1
            followups.remove(task_info)
        if cancelled:
            logger.info(f"activemessage: 已取消 {cancelled} 个待跟进任务，原因: {reason}")
        return cancelled

    # ========== 冷却检查 ==========
    def _cooldown_check(self, session_key: str) -> bool:
        """检查距离上次bot活动（包括正常回复和主动消息）是否已过最小触发时间。
        
        统一使用 idle_trigger_min_minutes 作为冷却时间，确保所有主动消息
        都尊重用户设置的最小间隔。
        """
        idle_config = self.config.get("idle_check_config", {})
        min_cooldown_minutes = idle_config.get("idle_trigger_min_minutes", 30)
        min_cooldown_seconds = min_cooldown_minutes * 60
        
        # 检查两个时间源中较近的那个：
        # 1. 上次主动消息发送时间
        # 2. 上次用户活跃时间（即上次正常对话的时间）
        latest_activity_iso = self.last_proactive_sent.get(session_key)
        
        user_record = self.user_records.get(session_key)
        if user_record and user_record.get("timestamp"):
            user_ts = user_record["timestamp"]
            if not latest_activity_iso:
                latest_activity_iso = user_ts
            else:
                # 取更晚的那个时间
                try:
                    if datetime.fromisoformat(user_ts) > datetime.fromisoformat(latest_activity_iso):
                        latest_activity_iso = user_ts
                except Exception:
                    pass
        
        if not latest_activity_iso:
            return True  # 无任何记录，通过
        
        try:
            latest_dt = datetime.fromisoformat(latest_activity_iso)
            elapsed = (datetime.now() - latest_dt).total_seconds()
            if elapsed < min_cooldown_seconds:
                logger.info(f"activemessage: 冷却未满 ({elapsed:.0f}s < {min_cooldown_seconds}s={min_cooldown_minutes}min)，跳过 {session_key}")
                return False
        except Exception:
            pass
        
        return True

    # ========== 统一定期检查任务 ==========
    async def _periodic_check_task(self):
        """统一的空闲检测后台任务（合并原短期+长期）"""
        while True:
            if self._stopped:
                logger.info("activemessage: 检测到停止标志，后台任务退出")
                return
            
            check_interval = self.config.get("idle_check_config", {}).get("check_interval_seconds", 200)
            await asyncio.sleep(check_interval)
            
            if self._stopped:
                return
            
            try:
                now = datetime.now()

                # 获取离线平台
                all_platforms = self.context.platform_manager.get_insts()
                offline_platform_names = {p.metadata.id for p in all_platforms if p._status.value != 'running'}

                # 数据清理：删除长期不活跃的记录
                cleanup_days = self.config.get("idle_check_config", {}).get("cleanup_inactive_days", 10)
                if cleanup_days > 0:
                    cleanup_seconds = cleanup_days * 24 * 3600
                    for sk in list(self.user_records.keys()):
                        rec = self.user_records.get(sk)
                        if rec and rec.get("timestamp"):
                            try:
                                last_t = datetime.fromisoformat(rec["timestamp"])
                                if (now - last_t).total_seconds() > cleanup_seconds:
                                    logger.info(f"activemessage: 清理超过{cleanup_days}天不活跃的记录: {sk}")
                                    self.user_records.pop(sk, None)
                                    self.idle_counters.pop(sk, None)
                                    self.last_proactive_sent.pop(sk, None)
                            except Exception:
                                pass

                idle_config = self.config.get("idle_check_config", {})
                max_consecutive = idle_config.get("max_consecutive_messages", 3)

                logger.debug(f"[{now.strftime('%H:%M:%S')}] activemessage: 执行空闲检测，追踪 {len(self.user_records)} 个会话")

                for session_key, record in list(self.user_records.items()):
                    try:
                        # 平台离线检查
                        platform_name = session_key.split(":")[0]
                        if platform_name in offline_platform_names:
                            continue

                        # 黑名单检查
                        if self._is_blocked(session_key):
                            continue

                        # 用户自己关闭了主动消息
                        if self._user_pref(session_key).get("off"):
                            continue

                        # 会话是否已切换
                        recorded_conv_id = record.get("conversation_id")
                        try:
                            actual_conv_id = await self.context.conversation_manager.get_curr_conversation_id(session_key)
                            if recorded_conv_id != actual_conv_id:
                                logger.info(f"activemessage: 用户 {session_key} 已切换对话，清理旧计时器")
                                self.user_records.pop(session_key, None)
                                self.idle_counters.pop(session_key, None)
                                continue
                        except Exception as e:
                            logger.warning(f"activemessage: 检查当前会话出错: {e}，跳过")
                            continue

                        # 时间检查
                        last_active_raw = record.get("timestamp")
                        trigger_seconds = record.get("trigger_seconds")
                        if not last_active_raw or not trigger_seconds:
                            continue

                        last_active = datetime.fromisoformat(last_active_raw)
                        inactive_seconds = (now - last_active).total_seconds()

                        if inactive_seconds < trigger_seconds:
                            continue

                        # 连续次数检查
                        current_count = self.idle_counters.get(session_key, {}).get("count", 0)
                        if current_count >= max_consecutive:
                            logger.info(f"activemessage: {session_key} 已达最大连续 {max_consecutive} 次，停止追发")
                            self.user_records.pop(session_key, None)
                            continue

                        # 发送前统一检查：免打扰、连续次数、冷却
                        if self._has_pending_followup(session_key):
                            continue
                        if not await self._can_send_proactive(
                            session_key,
                            bot_id=record.get("bot_id"),
                        ):
                            continue

                        # 概率检查
                        if not self._probability_check():
                            # 概率未中，重置计时器到当前时间，下次检查再掷骰
                            self.user_records[session_key]["timestamp"] = now.isoformat()
                            # 重新随机一个等待时间
                            self.user_records[session_key][
                                "trigger_seconds"
                            ] = self._random_delay_seconds(session_key)
                            continue

                        # === 所有检查通过，触发主动消息 ===
                        session_id = record.get("conversation_id")
                        if not session_id:
                            continue

                        logger.info(f"activemessage: {session_key} 空闲 {inactive_seconds:.0f}s (>={trigger_seconds}s)，触发第 {current_count + 1} 次主动消息")
                        
                        sent = False
                        try:
                            sent = await self.trigger_idle_message(
                                session_key,
                                session_id,
                                attempt_number=current_count + 1,
                                bot_id=record.get("bot_id"),
                            )
                        except Exception as e:
                            logger.error(f"activemessage: 向 {session_key} 发送主动消息异常: {e}")

                        if not sent:
                            continue

                        # 更新空闲时间戳；连续次数由统一发送标记负责
                        self.user_records[session_key]["timestamp"] = datetime.now().isoformat()
                        
                        # 重新随机下次等待时间
                        self.user_records[session_key][
                            "trigger_seconds"
                        ] = self._random_delay_seconds()

                    except Exception as e:
                        logger.error(f"activemessage: 检查 {session_key} 时出错: {e}", exc_info=True)

            except Exception as e:
                logger.error(f"activemessage: 空闲检测主循环出错: {e}", exc_info=True)


    # ========== 统一的主动消息生成 ==========
    async def trigger_idle_message(
        self,
        session_key: str,
        session_id: str,
        attempt_number: int = 1,
        bot_id: str | None = None,
    ):
        """触发一次主动消息。根据概率选择【续聊上下文】或【开启新话题】。"""
        if self._user_pref(session_key).get("off"):
            logger.info(f"activemessage: {session_key} 已自行关闭主动消息，跳过")
            return False
        if not await self._can_send_proactive(
            session_key, bot_id=bot_id
        ):
            return False
        logger.info(f"activemessage: 为 {session_key} 生成第 {attempt_number} 次主动消息...")

        # --- 计算沉默时长 ---
        human_readable_silence = "一会儿"
        last_chat_str = "不久前"
        silence_hours = 0.0
        try:
            user_record = self.user_records.get(session_key)
            last_raw = user_record and (user_record.get("last_chat_at") or user_record.get("timestamp"))
            if last_raw:
                last_dt = datetime.fromisoformat(last_raw)
                silence_td = datetime.now() - last_dt
                silence_hours = silence_td.total_seconds() / 3600
                human_readable_silence = format_timedelta_human_readable(silence_td)
                try:
                    last_chat_str = last_dt.astimezone(BUSINESS_TIMEZONE).strftime("%m月%d日 %H:%M")
                except Exception:
                    last_chat_str = last_dt.strftime("%m月%d日 %H:%M")
        except Exception as e:
            logger.warning(f"activemessage: 计算沉默时长出错: {e}")

        # --- 加载人格、记忆、历史 ---
        conversation = await self.context.conversation_manager.get_conversation(session_key, session_id)
        if not conversation:
            return False

        role_name = conversation.persona_id
        if not role_name or role_name == "[%None]":
            try:
                default_persona_v3 = await self.context.persona_manager.get_default_persona_v3(umo=session_key)
                if default_persona_v3:
                    role_name = default_persona_v3.get("name")
            except Exception:
                pass
        if not role_name:
            logger.error(f"activemessage: 无法为 {session_key} 找到人格，中止")
            return False

        persona_content = ""
        try:
            persona_object = await self.context.persona_manager.get_persona(persona_id=role_name)
            if persona_object:
                persona_content = persona_object.system_prompt
        except ValueError as e:
            logger.warning(f"activemessage: 获取人格 '{role_name}' 失败: {e}")

        # 加载核心记忆和日记
        core_memory_content = ""
        recent_diaries_text = ""
        historical_topics = ""
        user_id = session_key.split(":")[-1]
        role_name_without_ext = role_name.replace(".md", "")
        
        data_dir = getattr(self.context, 'corememory_data_path', None)
        if data_dir:
            try:
                core_memory_file = os.path.join(data_dir, "memory_summaries", f"{user_id}_{session_id}_{role_name_without_ext}.json")
                if os.path.exists(core_memory_file):
                    with open(core_memory_file, 'r', encoding='utf-8') as f:
                        core_memory_content = json.load(f).get("content", "")
            except Exception as e:
                logger.warning(f"activemessage: 加载核心记忆失败: {e}")
            
            try:
                user_diary_file = os.path.join(data_dir, "diaries", f"{user_id}_{session_id}_{role_name_without_ext}_diary.json")
                if os.path.exists(user_diary_file):
                    with open(user_diary_file, 'r', encoding='utf-8') as f:
                        diary_data = json.load(f)
                    if isinstance(diary_data, list) and diary_data:
                        recent_diaries = diary_data[-3:]
                        diary_text_parts = [f"[日记 {entry.get('timestamp', '')}] 摘要: {entry.get('summary', '')}" for entry in recent_diaries]
                        recent_diaries_text = "\n".join(diary_text_parts)
                        
                        # 历史回忆片段（用于新话题灵感）
                        historical_pool = diary_data[:-5] if len(diary_data) > 5 else []
                        if len(historical_pool) >= 3:
                            start_idx = random.randint(0, len(historical_pool) - 3)
                            snippet_len = random.randint(2, min(4, len(historical_pool) - start_idx))
                            memory_snippet = historical_pool[start_idx:start_idx + snippet_len]
                            historical_topic_parts = [f"[回忆 {entry.get('timestamp', '')}] 摘要: {entry.get('summary', '')}" for entry in memory_snippet]
                            historical_topics = "\n".join(historical_topic_parts)
            except Exception as e:
                logger.warning(f"activemessage: 加载日记失败: {e}")

        human_readable_history = "（无历史记录）"
        try:
            human_readable_history = await self.context.conversation_manager.get_human_readable_context(
                unified_msg_origin=session_key,
                conversation_id=session_id,
                page_size=20
            )
        except Exception as e:
            logger.warning(f"activemessage: 加载历史记录失败: {e}")

        current_time_str = datetime.now(BUSINESS_TIMEZONE).strftime('%Y-%m-%d %H:%M（北京时间，UTC+8，24小时制）')

        # --- 决定话题策略：续聊 or 新话题 ---
        new_topic_probability = self.config.get("idle_check_config", {}).get("new_topic_probability", 60)
        new_topic_probability = max(0, min(100, new_topic_probability))
        use_new_topic = random.randint(1, 100) <= new_topic_probability
        prompt_cfg = self.config.get("topic_prompt_config", {}) or {}
        if not use_new_topic and prompt_cfg.get("stale_switch_enabled", True):
            try:
                stale_hours = float(prompt_cfg.get("stale_switch_hours", 3))
            except (TypeError, ValueError):
                stale_hours = 3.0
            if silence_hours >= stale_hours:
                use_new_topic = True
                logger.info(f"activemessage: 距上次聊天 {silence_hours:.1f} 小时，超过 {stale_hours} 小时，改为开启新话题")
        
        strategy_label = "新话题" if use_new_topic else "续聊上下文"
        logger.info(f"activemessage: 话题策略 → {strategy_label} (新话题概率={new_topic_probability}%)")

        prompt_values = {
            "人设": persona_content,
            "角色名": role_name,
            "当前时间": current_time_str,
            "上次聊天时间": last_chat_str,
            "沉默时长": human_readable_silence,
            "第几次": attempt_number,
            "核心记忆": core_memory_content,
            "近期日记": recent_diaries_text,
            "回忆片段": historical_topics if historical_topics else "（暂无）",
            "对话历史": human_readable_history,
        }
        if use_new_topic:
            template = (prompt_cfg.get("new_topic_prompt") or "").strip() or DEFAULT_NEW_TOPIC_PROMPT
        else:
            template = (prompt_cfg.get("continue_prompt") or "").strip() or DEFAULT_CONTINUE_PROMPT
        idle_message_prompt = render_prompt(template, prompt_values)

        # --- 调用LLM生成 ---
        provider = self.proactive_provider()
        model_kwargs = self._model_kwargs(session_key)
        
        max_retries = 2
        message_to_send = ""
        current_history = json.loads(conversation.history) if conversation.history else []
        current_prompt = idle_message_prompt
        
        for retry_count in range(max_retries + 1):
            _l_is_group = "group" in session_key.split(":")[1].lower() if session_key.count(":") >= 2 else False
            response = await _ledger_billed_chat(  # ledger patch
                provider,
                None if _l_is_group else session_key.split(":")[-1],
                "proactive",
                prompt="（系统指令：请根据System Prompt中的角色和情景，生成一句自然的消息。）",
                system_prompt=current_prompt,
                contexts=[],
                **model_kwargs,
            )
            message_to_send = response.completion_text.strip() if response else ""
            
            if not message_to_send:
                logger.warning(f"activemessage: 第 {retry_count + 1} 次生成为空，跳过")
                break
            
            is_duplicate, similarity = check_message_duplicate(message_to_send, current_history, threshold=0.75, max_compare=10)
            
            if not is_duplicate:
                logger.info(f"activemessage: 查重通过 (最高相似度: {similarity:.2%})")
                break
            else:
                if retry_count < max_retries:
                    logger.warning(f"activemessage: 重复 (相似度: {similarity:.2%})，重试第 {retry_count + 1} 次")
                    current_prompt = idle_message_prompt + "\n\n[追加指令]: 你上一次生成的内容与历史消息重复了，请换一个完全不同的角度或话题重新生成。"
                else:
                    logger.warning(f"activemessage: 重试 {max_retries} 次仍重复，放弃")
                    message_to_send = ""

        if not message_to_send:
            return False

        async with self._get_send_lock(session_key):
            if not await self._can_send_proactive(
                session_key, bot_id=bot_id
            ):
                return False

            # --- 发送消息 ---
            try:
                message_segments = split_and_clean_message(message_to_send, self.config)
                if not message_segments:
                    return False
                self._mark_proactive_emit_started(session_key)
                for segment in message_segments:
                    if not await self._can_send_proactive(
                        session_key,
                        bot_id=bot_id,
                    ):
                        return False
                    await self.context.send_message(session_key, MessageChain([Plain(segment)]))
                    await asyncio.sleep(1.5)

                try:
                    assistant_message = {
                        "role": "assistant",
                        "content": [{"type": "text", "text": message_to_send}],
                    }
                    current_history.append(assistant_message)
                    await self.context.conversation_manager.update_conversation(
                        unified_msg_origin=session_key,
                        conversation_id=session_id,
                        history=current_history,
                    )
                except Exception as e:
                    logger.error(
                        f"activemessage: 写入历史记录失败: {e}",
                        exc_info=True,
                    )
                self._mark_proactive_sent(session_key)
                logger.info(f"activemessage: 已发送第 {attempt_number} 次主动消息 ({strategy_label}): {message_to_send[:80]}...")
                return True
            except Exception as e:
                logger.error(f"activemessage: 发送失败: {e}", exc_info=True)
                raise e


    # ========== 每次消息后的决策（活着的Ta） ==========
    async def decide_initiative_action(self, event: AstrMessageEvent, *args, **kwargs):
        if self._stopped:
            return
        
        session_key = event.unified_msg_origin
        bot_id = str(event.get_self_id() or "").strip()
        if bot_id:
            self.session_bot_ids[session_key] = bot_id
        
        # 群聊和黑名单检查：被屏蔽的会话不追踪、不创建任务
        if self._is_blocked(session_key):
            return
        
        is_user_message = event.message_str and event.message_str.strip()
        if not is_user_message and self._is_recent_proactive_emit(session_key):
            logger.info(f"activemessage: 跳过插件主动消息触发的二次决策: {session_key}")
            return

        if is_user_message:
            try:
                conversation_id = await self.context.conversation_manager.get_curr_conversation_id(session_key)
                
                # 更新空闲计时器
                random_timeout = self._random_delay_seconds(session_key)
                
                self.user_records[session_key] = {
                    "timestamp": datetime.now().isoformat(),
                    "last_chat_at": datetime.now().isoformat(),  # 只在用户发消息时更新
                    "conversation_id": conversation_id,
                    "trigger_seconds": random_timeout,
                    "bot_id": bot_id,
                }
                
                # 用户说话了 → 重置空闲计数
                if session_key in self.idle_counters:
                    del self.idle_counters[session_key]
                self._cancel_pending_followups(session_key, "用户发来新消息，旧跟进已过期")
                
                logger.info(f"activemessage: 用户 {session_key} 活跃，重置计时器 (下次触发约{random_timeout/60:.0f}分钟后)")

            except Exception as e:
                logger.error(f"activemessage: 更新用户记录出错: {e}")

        # --- "活着的Ta"决策功能 ---
        decision_config = self.config.get("decision_making_config", {})
        if not decision_config.get("enable_decision_making", True):
            return
        # 这个人没开回复追发（默认关闭，可在设置里改默认）：不调用决策，也不花这次的钱
        if not self._followup_on(session_key):
            return
        # 只在角色真的用模型回复之后才做决策；bill、开关指令这类指令回复不做（也不扣费）
        if "astrbot_ledger" in _ledger_sys.modules and not event.get_extra("ledger_llm"):
            return
                
        result = event.get_result()
        result_text = result.get_plain_text().strip() if result else ""
        if not result_text:
            return

        try:
            role_name = await get_persona_id(self.context, event) or "default"
            if not role_name:
                return

            persona_object = await self.context.persona_manager.get_persona(persona_id=role_name)
            persona_content = persona_object.system_prompt if persona_object else ""
            
            user_id = str(event.get_sender_id() or session_key.split(":")[-1])
            session_id = await self.context.conversation_manager.get_curr_conversation_id(event.unified_msg_origin)
            role_name_without_ext = role_name.replace('.md', '')

            data_dir = getattr(self.context, 'corememory_data_path', None)
            core_memory_content = ""
            if data_dir:
                core_memory_file = os.path.join(data_dir, "memory_summaries", f"{user_id}_{session_id}_{role_name_without_ext}.json")
                if os.path.exists(core_memory_file):
                    with open(core_memory_file, 'r', encoding='utf-8') as f:
                        core_memory_content = json.load(f).get("content", "")
            
            recent_diaries_text = ""
            if data_dir:
                user_diary_file = os.path.join(data_dir, "diaries", f"{user_id}_{session_id}_{role_name_without_ext}_diary.json")
                if os.path.exists(user_diary_file):
                    with open(user_diary_file, 'r', encoding='utf-8') as f:
                        diary_data = json.load(f)
                    if isinstance(diary_data, list) and diary_data:
                        recent_diaries = diary_data[-3:]
                        diary_text_parts = [f"[日记 {entry.get('timestamp', '')}] 摘要: {entry.get('summary', '')}" for entry in recent_diaries]
                        recent_diaries_text = "\n".join(diary_text_parts)

            history_context = await self.context.conversation_manager.get_human_readable_context(
                unified_msg_origin=event.unified_msg_origin, conversation_id=session_id, page_size=5
            )
            current_time_str = datetime.now(BUSINESS_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S（北京时间，UTC+8，24小时制）')
            
            existing_tasks_str = "无"
            task_list = []
            for task_type, tasks_info in self.scheduled_tasks.get(session_key, {}).items():
                for task_info in tasks_info:
                    if not task_info['task'].done():
                        task_list.append(f"- ID: {task_info['task'].get_name()}, 类型: {task_type}, 内容: '{task_info['message']}'")
            if task_list:
                existing_tasks_str = "\n".join(task_list)

            if is_user_message:
                context_text = f"{history_context}\n\nUser: {event.message_str}\nAssistant: {result_text}"
                decision_prompt = f"""[任务]: 对话行为分析与任务管理API
[情景]: 你刚刚回复了用户的消息。
[分析流程]: 审视[已存在的定时任务]和[最近的对话上下文]，判断是否要取消旧任务或创建新任务。

[核心规则]:
1. 如果你判断一个任务需要被取消，在`tasks_to_cancel`列表中生成包含`task_id`和`reason`字段的对象。
2. 只有当用户新消息明确使旧任务无意义时才取消它。
3. 最终输出必须是严格的JSON格式。

[关于创建跟进任务的指令]:
- 主动跟进是你的默认行为。只有当对话已经**明确结束**（如"晚安""拜拜""我去忙了"）时，才决策`none`。
- 如果对话还有延续空间，创建`delayed_followup`任务。
- 你只决定是否跟进以及跟进内容，不得决定或输出发送时间；发送时间由代码随机安排。

[参考数据]:
1. 角色设定: {persona_content}
2. 核心记忆: {core_memory_content}
3. 近期日记: {recent_diaries_text}
4. 已存在的定时任务: {existing_tasks_str}
5. 当前时间: {current_time_str}
6. 最近的对话上下文（assistant是你）: {context_text}
---
[输出格式]:
根据决策，从以下两种格式中二选一：
1. 对话**已明确结束**:
{{
  "action": "none",
  "tasks_to_cancel": [
    {{ "task_id": "xxx", "reason": "原因" }}
  ]
}}
2. 对话**仍在进行中**:
{{
  "action": "delayed_followup",
  "message": "对了，刚才说到那个...",
  "tasks_to_cancel": []
}}
【格式铁律】：`tasks_to_cancel`必须是包含对象的列表，即使为空。
[最终指令]: 生成决策JSON:
"""
            else:
                context_text = f"你刚刚主动给用户发送了以下消息，但用户还未回复：\nAssistant: {result_text}"
                decision_prompt = f"""[任务]: 主动行为自我反思与跟进决策
[情景]: 你刚刚主动给用户发了一条消息。
[分析流程]:
1. 分析你自己的话: 你发的是开放性问题？分享？还是问候？
2. 决策倾向: 倾向于创建跟进任务。只有当消息是完全不需要回应的独立陈述时才`none`。
3. 不能取消任何任务。
4. 你只决定是否跟进以及跟进内容，不得决定或输出发送时间；发送时间由代码随机安排。

[参考数据]:
1. 角色设定: {persona_content}
2. 核心记忆: {core_memory_content}
3. 近期日记: {recent_diaries_text}
4. 已存在的定时任务: {existing_tasks_str}
5. 当前时间: {current_time_str}
6. 最近的对话上下文（assistant是你）: {context_text}
---
[输出格式]:
1. 消息完全独立、不需要后续:
{{ "action": "none", "tasks_to_cancel": [] }}
2. 你想继续聊:
{{ "action": "delayed_followup", "message": "你觉得怎么样？", "tasks_to_cancel": [] }}
[最终指令]: 生成决策JSON:
"""
            
            provider = self.proactive_provider()
            response = await _ledger_billed_chat(  # ledger patch
                provider, event.get_sender_id(), "decision", event.get_group_id() or "",
                prompt="请进行决策。", system_prompt=decision_prompt, contexts=[],
                **self._model_kwargs(session_key))
            raw_response_text = response.completion_text if response else ""
            json_match = re.search(r'\{.*\}', raw_response_text, re.DOTALL)
            if not json_match:
                return
            
            decision = json.loads(json_match.group(0))
            if self.config.get("logging_config", {}).get("log_decision_json", False):
                logger.info(f"activemessage: 决策JSON: {decision}")
            
            # --- 处理任务取消 ---
            cancellation_requests = decision.get("tasks_to_cancel", [])
            if cancellation_requests and session_key in self.scheduled_tasks:
                for req in cancellation_requests:
                    task_id = req.get("task_id")
                    reason = req.get("reason", "未提供理由")
                    if not task_id:
                        continue
                    task_found = False
                    for task_type, tasks_info in self.scheduled_tasks.get(session_key, {}).items():
                        for task_info in list(tasks_info):
                            if task_info["task"].get_name() == task_id and not task_info["task"].done():
                                task_info["task"].cancel()
                                logger.info(f"activemessage: 取消任务 {task_id}，理由: {reason}")
                                tasks_info.remove(task_info)
                                task_found = True
                                break
                        if task_found:
                            break
            
            # --- 处理新任务创建 ---
            action = decision.get("action")
            message = decision.get("message")
            delay = self._random_delay_seconds(session_key)
            created_at = datetime.now()

            if action in ["delayed_reminder", "delayed_followup"] and message:
                if action == "delayed_followup":
                    self._cancel_pending_followups(session_key, "创建新的跟进任务")

                task_id = f"{action}_{int(datetime.now().timestamp())}_{random.randint(1000, 9999)}"
                
                async def _send_later(msg_to_send: str, current_session_key: str, _delay: int):
                    try:
                        await asyncio.sleep(_delay)
                        
                        # 停止标志检查（插件已卸载/禁用时阻止发送）
                        if self._stopped:
                            logger.info(f"activemessage: 延迟任务 {task_id} 检测到停止标志，放弃发送")
                            return

                        # 追发保质期：提前写好的话放太久就不发了
                        fcfg = self.config.get("followup_config", {}) or {}
                        if fcfg.get("followup_expire_enabled", True):
                            try:
                                expire_sec = float(fcfg.get("followup_expire_minutes", 90)) * 60
                            except (TypeError, ValueError):
                                expire_sec = 90 * 60
                            age = (datetime.now() - created_at).total_seconds()
                            if age > expire_sec:
                                logger.info(f"activemessage: 延迟任务 {task_id} 已放了 {age/60:.0f} 分钟，超过保质期，丢弃")
                                return

                        async with self._get_send_lock(current_session_key):
                            if not await self._can_send_proactive(
                                current_session_key,
                                bot_id=bot_id,
                                log_prefix=f"activemessage: 延迟任务 {task_id}",
                            ):
                                return

                            segments = split_and_clean_message(msg_to_send, self.config)
                            if not segments:
                                return
                            self._mark_proactive_emit_started(current_session_key)
                            for seg in segments:
                                if not await self._can_send_proactive(
                                    current_session_key,
                                    bot_id=bot_id,
                                    log_prefix=(
                                        f"activemessage: 延迟任务 {task_id}"
                                    ),
                                ):
                                    return
                                await self.context.send_message(current_session_key, MessageChain([Plain(seg)]))
                                await asyncio.sleep(1.5)

                            try:
                                conv_mgr = self.context.conversation_manager
                                convo_id = await conv_mgr.get_curr_conversation_id(
                                    current_session_key
                                )
                                conv = await conv_mgr.get_conversation(
                                    current_session_key, convo_id
                                )
                                if conv:
                                    hist = (
                                        json.loads(conv.history)
                                        if conv.history
                                        else []
                                    )
                                    hist.append(
                                        {
                                            "role": "assistant",
                                            "content": [
                                                {
                                                    "type": "text",
                                                    "text": msg_to_send,
                                                }
                                            ],
                                        }
                                    )
                                    await conv_mgr.update_conversation(
                                        unified_msg_origin=current_session_key,
                                        conversation_id=convo_id,
                                        history=hist,
                                    )
                            except Exception as e:
                                logger.error(
                                    f"activemessage: 延迟任务写入历史失败: {e}",
                                    exc_info=True,
                                )

                            self._mark_proactive_sent(current_session_key)
                        
                    except asyncio.CancelledError:
                        logger.info(f"activemessage: 延迟任务 {task_id} 已被取消")
                
                task = asyncio.create_task(_send_later(message, session_key, delay), name=task_id)
                task_info = {"task": task, "message": message}
                category = "reminders" if action == "delayed_reminder" else "followups"
                self.scheduled_tasks.setdefault(session_key, {}).setdefault(category, []).append(task_info)
        
        except Exception as e:
            logger.error(f"activemessage: 决策过程出错: {e}", exc_info=True)
