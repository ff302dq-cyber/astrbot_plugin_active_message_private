import asyncio
import builtins
import json
import sys
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .compat import PLUGIN_ID, load_compatible_state, migrate_plugin_config
from .core import ActiveMessageCore
from .model_picker import (
    RESET_WORDS,
    ModelListError,
    command_arg,
    cost_text,
    list_models,
    miss_text,
    model_pages,
    pick_model,
    with_price,
)


_PROCESS_REGISTRY_NAME = "_astrbot_activemessage_process_registry_v1"


def _get_process_registry() -> dict:
    """取得跨模块共享的进程级注册表。

    注册表挂在 builtins 上，因此同一插件从旧目录和新目录分别导入时仍会
    共享同一份状态。
    """
    registry = getattr(builtins, _PROCESS_REGISTRY_NAME, None)
    if not isinstance(registry, dict):
        registry = {}
        setattr(builtins, _PROCESS_REGISTRY_NAME, registry)
    return registry


def _claim_process_core(core: ActiveMessageCore) -> ActiveMessageCore | None:
    registry = _get_process_registry()
    previous = registry.get("active_core")
    if previous is not None and previous is not core:
        try:
            previous.stop()
        except Exception as exc:
            logger.error(f"主动消息插件：停止进程中的旧核心失败: {exc}", exc_info=True)
    registry["active_core"] = core
    return previous


def _release_process_core(core: ActiveMessageCore) -> None:
    registry = _get_process_registry()
    if registry.get("active_core") is core:
        registry.pop("active_core", None)



def _sys_reply(event, *texts):
    """系统类回复用话费小账本的折叠转发发出，和角色说话区分开"""
    import sys as _s
    m = _s.modules.get("astrbot_ledger")
    fr = getattr(m, "forward_result", None) if m else None
    return fr(event, *texts) if fr else event.plain_result("\n\n".join(texts))


class InitiativeMessagePlugin(Star):
    """
    主动消息插件（改造版）
    改造点：白名单→黑名单、合并短期/长期、概率触发、话题策略、修复追发bug
    """
    _active_core: ActiveMessageCore | None = None

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_file = None

        migrated_fields, imported_config_paths = migrate_plugin_config(self.config)
        if imported_config_paths:
            logger.info(
                "主动消息插件：已检查旧配置文件: %s",
                ", ".join(str(path) for path in imported_config_paths),
            )
        if migrated_fields:
            logger.info(
                "主动消息插件：已迁移旧配置字段: %s",
                ", ".join(migrated_fields),
            )

        # 清理同模块内的旧核心实例。
        if InitiativeMessagePlugin._active_core is not None:
            logger.info("主动消息插件：检测到旧的核心实例，正在清理...")
            InitiativeMessagePlugin._active_core.stop()
            InitiativeMessagePlugin._active_core = None

        self.core = ActiveMessageCore(self)
        previous = _claim_process_core(self.core)
        if previous is not None and previous is not self.core:
            logger.warning(
                "主动消息插件：检测到进程级旧核心并已停止；这通常来自热重载或重复插件目录 "
                f"old_instance={getattr(previous, 'instance_id', 'unknown')} "
                f"new_instance={self.core.instance_id} module={__name__} file={__file__}"
            )
        InitiativeMessagePlugin._active_core = self.core
        logger.info(
            "主动消息插件：核心已创建，开始后台初始化 "
            f"instance={self.core.instance_id} module={__name__} file={__file__} "
            f"context_id={id(context)} config_id={id(config)}"
        )
        
        asyncio.create_task(self._initialize_plugin())

    async def _initialize_plugin(self):
        try:
            # AstrBot 4.24 的 get_data_dir(name) 已返回插件专属目录，
            # 不能再拼一次插件名。
            plugin_data_dir = Path(StarTools.get_data_dir(PLUGIN_ID))
            plugin_data_dir.mkdir(parents=True, exist_ok=True)
            self.data_file = str(plugin_data_dir / "state.json")
            logger.info(f"主动消息插件状态文件: {self.data_file}")

            if not self.is_current_core(self.core):
                logger.warning(
                    f"主动消息插件：实例 {self.core.instance_id} 在加载状态前已被替换，停止初始化"
                )
                self.core.stop()
                return
            self._load_data()
            if not self.is_current_core(self.core):
                logger.warning(
                    f"主动消息插件：初始化期间实例 {self.core.instance_id} 已被替换，停止启动"
                )
                self.core.stop()
                return
            self.core.log_quiet_hours_config()
            self.core.start()
            logger.info("主动消息插件：初始化完成。")
        except Exception as e:
            logger.error(f"主动消息插件初始化失败: {e}", exc_info=True)

    async def on_stop(self):
        logger.info("主动消息插件：正在卸载...")
        was_current = self.is_current_core(self.core)
        if hasattr(self, 'core'):
            self.core.stop()
        if InitiativeMessagePlugin._active_core is self.core:
            InitiativeMessagePlugin._active_core = None
        _release_process_core(self.core)
        if was_current:
            self._save_data()
        else:
            logger.info(
                f"主动消息插件：实例 {self.core.instance_id} 已被替换，跳过旧状态回写"
            )
        logger.info("主动消息插件：清理完成。")

    def is_current_core(self, core: ActiveMessageCore) -> bool:
        return _get_process_registry().get("active_core") is core

    def _load_data(self):
        if self.data_file:
            try:
                data, source_paths = load_compatible_state(Path(self.data_file))
                if not source_paths:
                    return
                self.core.set_data(data)
                logger.info(
                    "主动消息插件：已加载并合并 %d 份历史状态: %s",
                    len(source_paths),
                    ", ".join(str(path) for path in source_paths),
                )
                # 统一回写到 AstrBot 4.24 的标准位置，旧文件保留作安全备份。
                self._save_data()
            except Exception as e:
                logger.error(f"主动消息插件：加载数据失败: {e}", exc_info=True)

    def _save_data(self):
        if not self.data_file:
            return
        try:
            data = self.core.get_data()
            with open(self.data_file, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
            logger.info("主动消息插件：数据已保存。")
        except Exception as e:
            logger.error(f"主动消息插件：保存数据失败: {e}", exc_info=True)

    @filter.after_message_sent(priority=1)
    async def decide_initiative_action(self, event: AstrMessageEvent, *args, **kwargs):
        if hasattr(self, 'core'):
            await self.core.decide_initiative_action(event, *args, **kwargs)

    # ========== 用户自助设置（ledger patch 一起加的）==========
    @filter.command("关闭主动消息")
    async def user_disable_active(self, event: AstrMessageEvent):
        """关闭这个角色空闲时主动找你"""
        uid = str(event.get_sender_id())
        self.core.user_prefs.setdefault(uid, {})["off"] = True
        self.core.save_user_prefs()
        yield _sys_reply(event, "【系统提示】已关闭主动消息，之后空闲时我不会主动找你了。回复后追发是另一个开关，发送“关闭回复追发”可以一起关掉。")

    @filter.command("开启主动消息")
    async def user_enable_active(self, event: AstrMessageEvent):
        """重新开启主动消息"""
        uid = str(event.get_sender_id())
        self.core.user_prefs.setdefault(uid, {})["off"] = False
        self.core.save_user_prefs()
        yield _sys_reply(event, "【系统提示】已开启主动消息。发送“主动消息频率 高/中/低”可以调整频率。")

    @filter.command("关闭回复追发")
    async def user_disable_followup(self, event: AstrMessageEvent):
        """关闭回复后决策和追发"""
        uid = str(event.get_sender_id())
        self.core.user_prefs.setdefault(uid, {})["followup_off"] = True
        self.core.save_user_prefs()
        if not event.get_group_id():
            try:
                self.core._cancel_pending_followups(event.unified_msg_origin, "用户关闭回复追发")
            except Exception:
                pass
        yield _sys_reply(event, "【系统提示】已关闭回复追发，我回复你之后不会再过一会儿追一句了，私聊每条消息也只算一次话费。")

    @filter.command("开启回复追发")
    async def user_enable_followup(self, event: AstrMessageEvent):
        """重新开启回复后决策和追发"""
        uid = str(event.get_sender_id())
        self.core.user_prefs.setdefault(uid, {})["followup_off"] = False
        self.core.save_user_prefs()
        yield _sys_reply(event, "【系统提示】已开启回复追发。")

    @filter.command("主动消息频率")
    async def user_set_active_freq(self, event: AstrMessageEvent, level: str = ""):
        """调整主动消息频率：高 / 中 / 低"""
        level = (level or "").strip()
        if level not in self.core.FREQ_FACTORS:
            uid = str(event.get_sender_id())
            cur = self.core.user_prefs.get(uid, {}).get("freq", "中")
            yield _sys_reply(event, f"【系统提示】当前频率：{cur}。发送“主动消息频率 高”、“主动消息频率 中”或“主动消息频率 低”来调整。")
            return
        uid = str(event.get_sender_id())
        self.core.user_prefs.setdefault(uid, {})["freq"] = level
        self.core.save_user_prefs()
        tip = {"高": "等待时间减半，会更常来找你", "中": "恢复默认频率", "低": "等待时间翻倍，会少打扰你一些"}[level]
        yield _sys_reply(event, f"【系统提示】主动消息频率已调成“{level}”：{tip}。下次你发消息后生效。")

    def _selectable_models(self) -> str:
        """自己的清单留空时，沿用话费小账本里填的那份"""
        own = str(self.config.get("selectable_models", "") or "")
        if own.strip():
            return own
        getter = getattr(sys.modules.get("astrbot_ledger"), "selectable_models", None)
        return str(getter() or "") if getter else ""

    @filter.command("amodel", alias={"Amodel", "AMODEL", "aModel", "AModel"})
    async def user_set_active_model(self, event: AstrMessageEvent):
        """自己换主动消息用的模型：amodel 序号或名字，写 default 恢复"""
        uid = str(event.get_sender_id() or "")
        if not uid:
            return
        text = command_arg(event.message_str, "amodel")
        if text.lower() in RESET_WORDS:
            self.core.set_user_model(uid)
            yield _sys_reply(event, "【系统提示】主动消息的模型已恢复默认，下次主动消息开始生效。")
            return
        try:
            provider = self.core.proactive_provider()
            models, prices, missing = await list_models(provider, self._selectable_models())
        except ModelListError as e:
            logger.warning(f"主动消息插件：获取模型清单失败: {e}")
            yield _sys_reply(event, "【系统提示】模型清单暂时拿不到，过一会儿再试试。")
            return
        if missing:
            logger.warning(f"主动消息插件：可选模型清单里有提供商没有的模型，已隐藏: {missing}")
        if not text:
            special = self.core.user_model(uid)
            current = special or str(provider.get_model() or "")
            intro = (
                f"【系统提示】你的主动消息模型：{with_price(current, prices) or '未知'}{'' if special else '（默认）'}\n\n"
                "amodel 序号或名字：换成清单里的模型，只影响私聊里发给你的主动消息和回复追发\n"
                "amodel default：恢复默认模型\n"
                "群里发指令记得在前面加唤醒词。平时聊天的模型是另一个设置，发送 cmodel 可以改。"
            )
            yield _sys_reply(event, intro, *model_pages(models, prices, current))
            return
        model, found = pick_model(text, models)
        if not model:
            yield _sys_reply(event, miss_text(text, found, models, prices))
            return
        self.core.set_user_model(uid, model)
        logger.info(f"主动消息插件：{uid} 把主动消息模型改为 {model}")
        yield _sys_reply(event, f"【系统提示】主动消息的模型已换成 {model}，下次主动消息开始生效，回复追发也用它，{cost_text(model, prices)}。")

    @filter.command("主动消息")
    async def test_initiative_message(self, event: AstrMessageEvent):
        """手动触发主动消息测试"""
        try:
            session_key = event.unified_msg_origin
            session_id = (
                await self.context.conversation_manager.get_curr_conversation_id(
                    session_key
                )
            )

            if not session_id:
                await event.send(event.plain_result("无法获取当前会话ID，测试失败。"))
                return

            await event.send(
                event.plain_result(
                    f"正在为当前会话 (ID: {session_id}) 手动触发一次主动消息测试..."
                )
            )
            bot_id = str(event.get_self_id() or "").strip()
            if bot_id:
                self.core.session_bot_ids[session_key] = bot_id
            await self.core.trigger_idle_message(
                session_key,
                session_id,
                bot_id=bot_id,
            )
            
        except Exception as e:
            logger.error(f"手动测试主动消息时出错: {e}", exc_info=True)
            await event.send(event.plain_result(f"测试失败: {e}"))
