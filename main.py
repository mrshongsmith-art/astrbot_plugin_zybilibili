import asyncio
import os
import tempfile

from bilibili_api import login_v2

from astrbot.api import AstrBotConfig, logger
from astrbot.api.all import *
from astrbot.api.event import AstrMessageEvent, MessageChain, MessageEventResult
from astrbot.api.event.filter import (
    PermissionType,
    command,
    permission_type,
)
from astrbot.api.message_components import Image, Plain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.umo_alias import get_umo_display_name

from .bili_client import BiliClient
from .constant import (
    DEFAULT_TEMPLATE,
    LOGO_PATH,
    VALID_FILTER_TYPES,
)
from .data_manager import DataManager
from .listener import DynamicListener
from .renderer import Renderer
from .utils import *


@register("astrbot_plugin_zybilibili", "樱小路真寻 ", "", "", "")
class Main(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.cfg = config
        self.context = context

        self.rai = self.cfg.get("rai", True)
        # 读取样式配置
        self.style = self.cfg.get("renderer_template", DEFAULT_TEMPLATE)

        self.data_manager = DataManager()
        self._sync_subscription_rules_from_data()
        self.renderer = Renderer(self, self.rai, self.style)

        # 优先使用 DataManager 中的凭据
        saved_credential = self.data_manager.get_credential()
        if saved_credential:
            self.bili_client = BiliClient(credential_dict=saved_credential)
        else:
            self.bili_client = BiliClient(sessdata=self.cfg.get("sessdata"))

        self.dynamic_listener = DynamicListener(
            context=self.context,
            data_manager=self.data_manager,
            bili_client=self.bili_client,
            renderer=self.renderer,
            cfg=self.cfg,
        )
        self._restart_lock = asyncio.Lock()
        self._restart_task: asyncio.Task | None = None
        self._start_tasks()

    def _filter_types_to_push_types(self, filter_types: list[str]) -> list[str]:
        """Convert legacy filtered dynamic types to enabled push type labels.

        Args:
            filter_types: Legacy type keys that should be filtered out.

        Returns:
            Chinese push type labels that should stay enabled in WebUI rules.
        """
        all_types = {
            "live": "直播",
            "forward": "转发",
            "lottery": "抽奖",
            "video": "视频",
            "article": "专栏",
            "draw": "图文",
        }
        return [label for key, label in all_types.items() if key not in filter_types]

    def _push_types_to_filter_types(self, push_types: list[str]) -> list[str]:
        """Convert enabled WebUI push type labels to legacy filtered type keys.

        Args:
            push_types: Chinese push type labels enabled in WebUI rules.

        Returns:
            Legacy type keys that should be filtered out.
        """
        all_types = {
            "live": "直播",
            "forward": "转发",
            "lottery": "抽奖",
            "video": "视频",
            "article": "专栏",
            "draw": "图文",
        }
        enabled = set(push_types or [])
        return [key for key, label in all_types.items() if label not in enabled]

    def _target_id_from_umo(self, umo: str) -> str:
        """Extract the user-facing target ID from a UMO string.

        Args:
            umo: Unified message origin.

        Returns:
            The group or user ID part used in the WebUI.
        """
        session_id = str(umo).split(":", 2)[-1]
        return session_id.split("_")[-1]

    def _umo_from_rule(self, rule: dict) -> str:
        """Resolve a complete UMO from a WebUI subscription rule.

        Args:
            rule: WebUI subscription rule.

        Returns:
            Complete UMO when available, otherwise an empty string.
        """
        target_id = str(rule.get("target_id", "")).strip()
        umo = str(rule.get("umo", "")).strip()
        if umo and (not target_id or self._target_id_from_umo(umo) == target_id):
            return umo
        if not target_id:
            return ""
        matched = [
            old_umo
            for old_umo in self.data_manager.get_all_subscriptions()
            if self._target_id_from_umo(old_umo) == target_id
        ]
        if len(matched) == 1:
            return matched[0]
        return f"default:GroupMessage:{target_id}"

    def _build_subscription_entry(
        self, sub: dict | None, uid: str, filter_types: list[str] | None = None
    ) -> dict:
        """Build one WebUI UID subscription entry.

        Args:
            sub: Existing stored subscription data.
            uid: UP UID.
            filter_types: Legacy filtered type keys.

        Returns:
            Template-list entry for one UP subscription.
        """
        return {
            "__template_key": "up_subscription",
            "uid": uid,
            "up_name": str((sub or {}).get("up_name", "")).strip() or uid,
            "filter_types": self._filter_types_to_push_types(
                filter_types
                if filter_types is not None
                else (sub or {}).get("filter_types", []) or []
            ),
            "enabled": True,
        }

    def _build_subscription_rule(self, umo: str, subs: list[dict]) -> dict:
        """Build one WebUI session subscription rule.

        Args:
            umo: Complete unified message origin.
            subs: Existing stored subscriptions for this session.

        Returns:
            Template-list entry for one session.
        """
        return {
            "__template_key": "subscription_rule",
            "target_id": self._target_id_from_umo(umo),
            "umo": umo,
            "session_name": "",
            "subscriptions": [
                self._build_subscription_entry(sub, str(sub.get("uid")))
                for sub in subs
                if sub.get("uid") is not None
            ],
        }

    def _sync_subscription_rules_from_data(self):
        """Populate WebUI subscription rules from existing stored subscriptions."""
        all_subs = self.data_manager.get_all_subscriptions()
        rules = self.cfg.get("subscription_rules", [])
        if not all_subs and not rules:
            return

        migrated = bool(self.cfg.get("subscription_rules_migrated", False))
        changed = False
        if not migrated and (not isinstance(rules, list) or not rules):
            rules = []
            for umo, subs in all_subs.items():
                rules.append(self._build_subscription_rule(umo, subs))
            changed = True
            migrated = True
        elif not migrated and isinstance(rules, list) and rules:
            migrated = True
            changed = True

        grouped_rules: dict[str, dict] = {}
        ordered_keys: list[str] = []
        for rule in rules:
            if not isinstance(rule, dict):
                continue

            rule.setdefault("__template_key", "subscription_rule")
            rule.setdefault("target_id", self._target_id_from_umo(rule.get("umo", "")))
            rule["umo"] = self._umo_from_rule(rule)
            rule.setdefault("session_name", "")
            key = rule["umo"] or rule.get("target_id", "")
            if not key:
                continue

            if key not in grouped_rules:
                grouped_rules[key] = {
                    "__template_key": "subscription_rule",
                    "target_id": rule.get("target_id", ""),
                    "umo": rule.get("umo", ""),
                    "session_name": rule.get("session_name", ""),
                    "subscriptions": [],
                }
                ordered_keys.append(key)

            if isinstance(rule.get("subscriptions"), list):
                for sub_rule in rule.get("subscriptions", []):
                    if not isinstance(sub_rule, dict):
                        continue
                    uid_str = str(sub_rule.get("uid", "")).strip()
                    if not uid_str:
                        continue
                    grouped_rules[key]["subscriptions"].append(
                        {
                            "__template_key": "up_subscription",
                            "uid": uid_str,
                            "up_name": str(sub_rule.get("up_name", "")).strip()
                            or uid_str,
                            "filter_types": sub_rule.get(
                                "filter_types",
                                ["直播", "转发", "抽奖", "视频", "专栏", "图文"],
                            ),
                            "enabled": sub_rule.get("enabled", True),
                        }
                    )
                continue

            if isinstance(rule.get("uids"), list):
                for uid in rule.get("uids", []):
                    uid_str = str(uid).strip()
                    if not uid_str:
                        continue
                    grouped_rules[key]["subscriptions"].append(
                        self._build_subscription_entry(
                            None,
                            uid_str,
                            self._push_types_to_filter_types(
                                rule.get("filter_types", [])
                            ),
                        )
                    )
                changed = True
                continue

            uid_str = str(rule.get("uid", "")).strip()
            if uid_str:
                grouped_rules[key]["subscriptions"].append(
                    {
                        "__template_key": "up_subscription",
                        "uid": uid_str,
                        "up_name": str(rule.get("up_name", "")).strip() or uid_str,
                        "filter_types": rule.get(
                            "filter_types",
                            ["直播", "转发", "抽奖", "视频", "专栏", "图文"],
                        ),
                        "enabled": rule.get("enabled", True),
                    }
                )
                changed = True

        rules = [grouped_rules[key] for key in ordered_keys]
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            for sub_rule in rule.get("subscriptions", []):
                if not isinstance(sub_rule, dict):
                    continue
                sub_rule.setdefault("__template_key", "up_subscription")
                sub_rule["uid"] = str(sub_rule.get("uid", "")).strip()
                sub_rule.setdefault("up_name", "")
                if not str(sub_rule.get("up_name", "")).strip():
                    sub_rule["up_name"] = sub_rule["uid"]
                    changed = True
                sub_rule.setdefault(
                    "filter_types",
                    ["直播", "转发", "抽奖", "视频", "专栏", "图文"],
                )
                sub_rule.setdefault("enabled", True)

        self.cfg["subscription_rules"] = rules
        if self.cfg.get("subscription_rules_migrated") != migrated:
            self.cfg["subscription_rules_migrated"] = migrated
            changed = True
        if migrated:
            new_subs = {}
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                umo = self._umo_from_rule(rule)
                if not umo:
                    continue
                new_subs.setdefault(umo, [])
                existing_by_uid = {
                    str(sub.get("uid")): sub
                    for sub in all_subs.get(umo, [])
                    if sub.get("uid") is not None
                }
                for sub_rule in rule.get("subscriptions", []):
                    if not isinstance(sub_rule, dict) or not sub_rule.get(
                        "enabled", True
                    ):
                        continue
                    uid_str = str(sub_rule.get("uid", "")).strip()
                    if not uid_str:
                        continue
                    sub = existing_by_uid.get(uid_str, {}).copy()
                    sub.update(
                        {
                            "uid": int(uid_str) if uid_str.isdigit() else uid_str,
                            "up_name": str(sub_rule.get("up_name", "")).strip(),
                            "is_live": sub.get("is_live", False),
                            "filter_types": self._push_types_to_filter_types(
                                sub_rule.get("filter_types", [])
                            ),
                            "filter_regex": sub.get("filter_regex", []),
                            "recent_ids": sub.get("recent_ids", []),
                        }
                    )
                    sub.setdefault("last", "")
                    new_subs[umo].append(sub)
            if new_subs != all_subs:
                self.data_manager.data["bili_sub_list"] = new_subs
                self.data_manager.save_sync()
        if changed:
            self.cfg.save_config()

    def _upsert_subscription_rule_config(self, sub_user: str, sub_data: dict):
        """Upsert one subscription into the WebUI config rules.

        Args:
            sub_user: Subscription target UMO.
            sub_data: Stored subscription data.
        """
        uid = sub_data.get("uid")
        uid_str = str(uid).strip()
        if not sub_user or not uid_str:
            return

        rules = self.cfg.get("subscription_rules", [])
        if not isinstance(rules, list):
            rules = []

        target_rule = None
        for rule in rules:
            if isinstance(rule, dict) and self._umo_from_rule(rule) == sub_user:
                target_rule = rule
                break

        if target_rule is None:
            target_rule = {
                "__template_key": "subscription_rule",
                "target_id": self._target_id_from_umo(sub_user),
                "umo": sub_user,
                "session_name": "",
                "subscriptions": [],
            }
            rules.append(target_rule)

        target_rule.setdefault("__template_key", "subscription_rule")
        target_rule["target_id"] = self._target_id_from_umo(sub_user)
        target_rule["umo"] = sub_user
        target_rule.setdefault("session_name", "")
        target_rule.setdefault("subscriptions", [])

        target_sub = None
        for sub_rule in target_rule["subscriptions"]:
            if isinstance(sub_rule, dict) and str(sub_rule.get("uid", "")) == uid_str:
                target_sub = sub_rule
                break

        if target_sub is None:
            target_sub = {"__template_key": "up_subscription"}
            target_rule["subscriptions"].append(target_sub)

        target_sub.update(
            {
                "__template_key": "up_subscription",
                "uid": uid_str,
                "up_name": str(sub_data.get("up_name", "")).strip() or uid_str,
                "filter_types": self._filter_types_to_push_types(
                    sub_data.get("filter_types", []) or []
                ),
                "enabled": True,
            }
        )
        self.cfg["subscription_rules"] = rules
        self.cfg["subscription_rules_migrated"] = True
        self.cfg.save_config()

    def _remove_subscription_rule_config(self, sub_user: str, uid: int | str):
        """Remove one subscription from the WebUI config rules.

        Args:
            sub_user: Subscription target UMO.
            uid: UP UID to remove.
        """
        uid_str = str(uid).strip()
        rules = self.cfg.get("subscription_rules", [])
        if not uid_str or not isinstance(rules, list):
            return

        next_rules = []
        changed = False
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            if self._umo_from_rule(rule) != sub_user:
                next_rules.append(rule)
                continue
            subscriptions = [
                sub_rule
                for sub_rule in rule.get("subscriptions", [])
                if not (
                    isinstance(sub_rule, dict)
                    and str(sub_rule.get("uid", "")).strip() == uid_str
                )
            ]
            if len(subscriptions) != len(rule.get("subscriptions", [])):
                changed = True
            if subscriptions:
                rule["subscriptions"] = subscriptions
                next_rules.append(rule)

        if changed:
            self.cfg["subscription_rules"] = next_rules
            self.cfg.save_config()

    def _remove_missing_subscription_rules_from_config(self):
        """Drop WebUI config rules that no longer exist in stored subscriptions."""
        all_subs = self.data_manager.get_all_subscriptions()
        active_umos = set(all_subs)
        rules = self.cfg.get("subscription_rules", [])
        if not isinstance(rules, list):
            return

        next_rules = [
            rule
            for rule in rules
            if isinstance(rule, dict) and self._umo_from_rule(rule) in active_umos
        ]
        if len(next_rules) != len(rules):
            self.cfg["subscription_rules"] = next_rules
            self.cfg.save_config()

    async def _refresh_subscription_up_names(self):
        """Fill WebUI subscription names from Bilibili user info."""
        rules = self.cfg.get("subscription_rules", [])
        if not isinstance(rules, list) or not rules:
            return

        uid_names: dict[str, str] = {}
        changed = False
        data_changed = False
        all_subs = self.data_manager.get_all_subscriptions()

        for rule in rules:
            if not isinstance(rule, dict):
                continue
            for sub_rule in rule.get("subscriptions", []):
                if not isinstance(sub_rule, dict):
                    continue
                uid = str(sub_rule.get("uid", "")).strip()
                if not uid or not uid.isdigit():
                    continue
                if uid not in uid_names:
                    info, _ = await self.bili_client.get_user_info(int(uid))
                    uid_names[uid] = str((info or {}).get("name", "")).strip()
                up_name = uid_names[uid]
                if not up_name:
                    continue
                if sub_rule.get("up_name") != up_name:
                    sub_rule["up_name"] = up_name
                    changed = True

        for subs in all_subs.values():
            for sub in subs:
                uid = str(sub.get("uid", "")).strip()
                up_name = uid_names.get(uid, "")
                if up_name and sub.get("up_name") != up_name:
                    sub["up_name"] = up_name
                    data_changed = True

        if changed:
            self.cfg["subscription_rules"] = rules
            self.cfg.save_config()
        if data_changed:
            self.data_manager.save_sync()

    async def _refresh_subscription_rule_session_names(self):
        """Fill WebUI subscription rule session names from known UMO aliases."""
        rules = self.cfg.get("subscription_rules", [])
        if not isinstance(rules, list) or not rules:
            return

        umos = [
            rule.get("umo")
            for rule in rules
            if isinstance(rule, dict) and rule.get("umo")
        ]
        if not umos:
            return

        aliases = await self.context.get_db().get_umo_aliases(umos)
        alias_map = {alias.umo: alias for alias in aliases}
        changed = False

        for rule in rules:
            if not isinstance(rule, dict):
                continue
            umo = rule.get("umo")
            if not umo:
                continue
            alias = alias_map.get(umo)
            session_name = get_umo_display_name(
                umo=umo,
                auto_name=alias.auto_name if alias else None,
                user_alias=alias.user_alias if alias else None,
            )
            if session_name == umo:
                group_name = await self._try_get_group_name(umo)
                if group_name:
                    session_name = group_name
            if session_name and rule.get("session_name") != session_name:
                rule["session_name"] = session_name
                changed = True

        if changed:
            self.cfg["subscription_rules"] = rules
            self.cfg.save_config()

    async def _try_get_group_name(self, umo: str) -> str:
        """Try to resolve a group display name from loaded platform adapters.

        Args:
            umo: Unified message origin.

        Returns:
            Group name when available, otherwise an empty string.
        """
        try:
            session = MessageSession.from_str(umo)
        except Exception:
            return ""
        if session.message_type != MessageType.GROUP_MESSAGE:
            return ""

        group_id = session.session_id.split("_")[-1]
        for platform in self.context.platform_manager.platform_insts:
            if platform.meta().id != session.platform_name:
                continue
            bot = getattr(platform, "bot", None)
            call_action = getattr(bot, "call_action", None)
            if not call_action:
                continue
            try:
                info = await call_action("get_group_info", group_id=int(group_id))
            except Exception as e:
                logger.debug(f"获取群名称失败 ({umo}): {e}")
                continue
            group_name = str(info.get("group_name", "")).strip() if info else ""
            if group_name:
                return group_name
        return ""

    def _start_tasks(self):
        """启动或重启后台任务。"""
        self._restart_task = asyncio.create_task(self._restart_background_tasks())
        asyncio.create_task(self._refresh_subscription_rule_session_names())
        asyncio.create_task(self._refresh_subscription_up_names())

    async def _cancel_task(self, task_name: str):
        task = getattr(self, task_name, None)
        if not task or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"停止任务 {task_name} 时发生错误: {e}")

    async def _restart_background_tasks(self):
        async with self._restart_lock:
            await self._cancel_task("dynamic_listener_task")
            await self._cancel_task("refresh_task")

            self.dynamic_listener_task = asyncio.create_task(
                self.dynamic_listener.start()
            )
            self.refresh_task = asyncio.create_task(
                self.bili_client.start_refresh(
                    on_refreshed=self.data_manager.set_credential
                )
            )

    @command("bili_login")
    @permission_type(PermissionType.ADMIN)
    async def bili_login(self, event: AstrMessageEvent):
        """扫码登录 Bilibili。"""
        if event.get_group_id():
            return MessageEventResult().message(
                "仅支持管理员在私聊中使用'/bili_login'指令。"
            )

        login_obj = login_v2.QrCodeLogin()
        await login_obj.generate_qrcode()

        # 获取二维码图片路径
        qr_path = os.path.join(tempfile.gettempdir(), "qrcode.png")

        await event.send(
            MessageChain()
            .message("请使用 Bilibili App 扫描下方二维码登录：")
            .file_image(qr_path)
        )

        # 轮询状态
        try:
            while True:
                state = await login_obj.check_state()
                if state == login_v2.QrCodeLoginEvents.DONE:
                    credential = login_obj.get_credential()
                    # 保存凭据
                    self.bili_client.credential = credential
                    cred_dict = self.bili_client.get_credential_dict()
                    if cred_dict is not None:
                        await self.data_manager.set_credential(cred_dict)
                        await self._restart_background_tasks()
                        await event.send(MessageChain().message("✅ 登录成功！"))
                    else:
                        await event.send(
                            MessageChain().message("❌ 登录失败：无法获取凭据。")
                        )
                    break
                elif state == login_v2.QrCodeLoginEvents.TIMEOUT:
                    await event.send(
                        MessageChain().message("❌ 登录超时，请重新执行 /bili_login。")
                    )
                    break

                await asyncio.sleep(2)
        except Exception as e:
            logger.error(f"登录过程中发生错误: {e}")
            await event.send(MessageChain().message(f"❌ 登录失败: {str(e)}"))

    @command("bili_logout")
    @permission_type(PermissionType.ADMIN)
    async def bili_logout(self):
        """登出 Bilibili，清除凭据。"""
        self.bili_client.credential = None
        await self.data_manager.clear_credential()
        self.bili_client = BiliClient(sessdata=self.cfg.get("sessdata"))
        self.dynamic_listener.bili_client = self.bili_client
        await self._restart_background_tasks()
        return MessageEventResult().message("✅ 已登出 Bilibili，凭据已清除。")

    @command("bili_sub", alias={"订阅动态"})
    async def dynamic_sub(self, event: AstrMessageEvent, uid: str, input: GreedyStr):
        args = input.strip().split(" ") if input.strip() else []

        filter_types: list[str] = []
        filter_regex: list[str] = []
        for arg in args:
            if arg in VALID_FILTER_TYPES:
                filter_types.append(arg)
            else:
                filter_regex.append(arg)

        sub_user = event.unified_msg_origin
        if not uid.isdigit():
            return MessageEventResult().message("UID 格式错误")

        # 检查是否已经存在该订阅
        if await self.data_manager.update_subscription(
            sub_user, int(uid), filter_types, filter_regex
        ):
            # 如果已存在，更新其过滤条件
            existing = self.data_manager.get_subscription(sub_user, int(uid))
            if existing:
                self._upsert_subscription_rule_config(sub_user, existing)
            return MessageEventResult().message("该动态已订阅，已更新过滤条件。")
        # 以下为新增订阅
        _sub_data = {
            "uid": int(uid),
            "last": "",
            "is_live": False,
            "filter_types": filter_types,
            "filter_regex": filter_regex,
            "recent_ids": [],
        }
        usr_info = None
        msg = "订阅成功，但获取 UP 主信息失败。"
        stored_sub = _sub_data
        try:
            # 获取最新一条动态 (用于初始化 last_id)
            dyn = await self.bili_client.get_latest_dynamics(int(uid))
            if dyn:
                await self.data_manager.add_subscription(sub_user, _sub_data)
                result_list = await self.dynamic_listener._parse_and_filter_dynamics(
                    dyn, _sub_data
                )
                for render_data, dyn_id in reversed(result_list):
                    if dyn_id:
                        await self.data_manager.update_last_dynamic_id(
                            sub_user, int(uid), dyn_id
                        )
                stored_sub = (
                    self.data_manager.get_subscription(sub_user, int(uid)) or _sub_data
                )
        except Exception as e:
            logger.error(f"获取初始动态失败: {e}")
        finally:
            # 保存配置
            await self.data_manager.add_subscription(sub_user, stored_sub)
        # 获取用户信息(可能412，故后置)
        try:
            usr_info, msg = await self.bili_client.get_user_info(int(uid))
        except Exception as e:
            logger.error(f"获取用户信息失败: {e}")
            msg = f"订阅成功，但获取 UP 主信息失败: {e}"

        if not usr_info:
            self._upsert_subscription_rule_config(sub_user, stored_sub)
            return MessageEventResult().message(msg)

        try:
            mid = usr_info.get("mid", uid)
            name = usr_info.get("name", str(uid))
            stored_sub["up_name"] = name
            await self.data_manager.add_subscription(sub_user, stored_sub)
            self._upsert_subscription_rule_config(sub_user, stored_sub)
            sex = usr_info.get("sex", "未知")
            avatar = usr_info.get("face", "")
            filter_desc = ""
            if filter_types:
                filter_desc += f"<br>过滤类型: {', '.join(filter_types)}"
            if filter_regex:
                filter_desc += f"<br>过滤正则: {filter_regex}"

            render_data = await create_render_data()
            render_data["uid"] = uid
            render_data["name"] = "AstrBot"
            if LOGO_PATH:
                render_data["avatar"] = await image_to_base64(LOGO_PATH)
            else:
                render_data["avatar"] = ""
            render_data["text"] = (
                f"📣 订阅成功！<br>"
                f"UP 主: {name} | 性别: {sex}"
                f"{filter_desc}"  # 显示过滤信息
            )
            render_data["image_urls"] = [avatar]
            render_data["url"] = f"https://space.bilibili.com/{mid}"
            render_data["qrcode"] = await create_qrcode(render_data["url"])
            if self.rai:
                img_path = await self.renderer.render_dynamic(render_data)
                if img_path:
                    await event.send(
                        MessageChain().file_image(img_path).message(render_data["url"])
                    )
                else:
                    msg = "渲染图片失败了 (´;ω;`)"
                    text = "\n".join(
                        filter(None, render_data.get("text", "").split("<br>"))
                    )
                    await event.send(
                        MessageChain().message(msg).message(text).url_image(avatar)
                    )
            else:
                chain = [
                    Plain(render_data["text"]),
                    Image.fromURL(avatar),
                ]
                return MessageEventResult(chain=chain, use_t2i_=False)
        except Exception as e:
            logger.warning(f"订阅出现问题: {e}")
            return MessageEventResult().message(f"订阅成功！但是:{e}")

    @command("bili_sub_list", alias={"订阅列表"})
    async def sub_list(self, event: AstrMessageEvent):
        """查看 bilibili 动态监控列表"""
        sub_user = event.unified_msg_origin
        ret = """订阅列表：\n"""
        subs = self.data_manager.get_subscriptions_by_user(sub_user)

        if not subs:
            return MessageEventResult().message("无订阅")
        else:
            for idx, uid_sub_data in enumerate(subs):
                uid = uid_sub_data["uid"]
                info, _ = await self.bili_client.get_user_info(int(uid))
                if not info:
                    ret += f"{idx + 1}. {uid} - 无法获取 UP 主信息\n"
                else:
                    name = info["name"]
                    ret += f"{idx + 1}. {uid} - {name}\n"
            return MessageEventResult().message(ret)

    @command("bili_sub_del", alias={"订阅删除"})
    async def sub_del(self, event: AstrMessageEvent, uid: str):
        """删除 bilibili 动态监控"""
        sub_user = event.unified_msg_origin
        if not uid or not uid.isdigit():
            return MessageEventResult().message("参数错误，请提供正确的UID。")

        uid2del = int(uid)

        if await self.data_manager.remove_subscription(sub_user, uid2del):
            self._remove_subscription_rule_config(sub_user, uid2del)
            return MessageEventResult().message("删除成功")
        else:
            return MessageEventResult().message("未找到指定的订阅")

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_del", alias={"全局删除"})
    async def global_sub_del(self, event: AstrMessageEvent, umo: str = ""):
        """管理员指令。通过 UMO 删除某一个群聊或者私聊的所有订阅。"""
        if not umo:
            umo = event.unified_msg_origin

        if not is_valid_umo(umo):
            return MessageEventResult().message(
                "格式错误。请提供完整的 UMO (如 platform:type:id)。\n"
                "提示：您可以先使用 /全局列表 查看所有已订阅会话的 UMO，然后复制完整的 UMO 进行删除。\n"
                "示例：/全局删除 aiocqhttp:group:123456"
            )

        msg = await self.data_manager.remove_all_for_user(umo)
        self._remove_missing_subscription_rules_from_config()
        return MessageEventResult().message(msg)

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_sub", alias={"全局订阅"})
    async def global_sub_add(
        self, event: AstrMessageEvent, umo: str, uid: str, input: GreedyStr
    ):
        """管理员指令。通过 UID 添加某一个用户的所有订阅。"""
        if not is_valid_umo(umo) or not uid.isdigit():
            return MessageEventResult().message(
                "请提供正确的UMO与UID。使用 /sid 指令查看当前会话的 UMO 或参考 WebUI-自定义规则。"
            )
        args = input.strip().split(" ") if input.strip() else []
        filter_types: list[str] = []
        filter_regex: list[str] = []
        for arg in args:
            if arg in VALID_FILTER_TYPES:
                filter_types.append(arg)
            else:
                filter_regex.append(arg)

        if await self.data_manager.update_subscription(
            umo, int(uid), filter_types, filter_regex
        ):
            existing = self.data_manager.get_subscription(umo, int(uid))
            if existing:
                self._upsert_subscription_rule_config(umo, existing)
            return MessageEventResult().message("该动态已订阅，已更新过滤条件")

        _sub_data = {
            "uid": int(uid),
            "last": "",
            "is_live": False,
            "filter_types": filter_types,
            "filter_regex": filter_regex,
            "recent_ids": [],
        }
        usr_info = None
        msg = "订阅完成，但获取 UP 主信息失败。"
        stored_sub = _sub_data
        try:
            dyn = await self.bili_client.get_latest_dynamics(int(uid))
            if dyn:
                await self.data_manager.add_subscription(umo, _sub_data)
                result_list = await self.dynamic_listener._parse_and_filter_dynamics(
                    dyn, _sub_data
                )
                for _, dyn_id in reversed(result_list):
                    if dyn_id:
                        await self.data_manager.update_last_dynamic_id(
                            umo, int(uid), dyn_id
                        )
                stored_sub = (
                    self.data_manager.get_subscription(umo, int(uid)) or _sub_data
                )

            usr_info, msg = await self.bili_client.get_user_info(int(uid))
        except Exception as e:
            logger.error(f"获取初始动态失败: {e}")
            msg = f"订阅完成，但初始化时出现异常: {e}"
        finally:
            # 保存配置
            if usr_info:
                stored_sub["up_name"] = usr_info.get("name", str(uid))
            await self.data_manager.add_subscription(umo, stored_sub)
            self._upsert_subscription_rule_config(umo, stored_sub)
            if not usr_info:
                return MessageEventResult().message(msg)
            else:
                return MessageEventResult().message(
                    f"订阅完成，已为{umo}添加订阅{uid}，详情见日志。"
                )

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_list", alias={"全局列表"})
    async def global_list(self, event: AstrMessageEvent):
        """管理员指令。查看所有订阅者"""
        ret = "订阅会话列表：\n"
        all_subs = self.data_manager.get_all_subscriptions()
        if not all_subs:
            return MessageEventResult().message("没有任何会话订阅过。")

        for sub_user in all_subs:
            ret += f"- {sub_user}\n"
            for sub in all_subs[sub_user]:
                uid = sub.get("uid")
                ret += f"  - {uid}\n"
        return MessageEventResult().message(ret)

    @command("bili帮助", alias={"bilihelp"})
    async def bili_help(self, event: AstrMessageEvent):
        """查看 Bilibili 插件帮助"""
        help_text = (
            "📺 astrbot_plugin_zybilibili 帮助\n"
            "━━━━━━━━━━━━━━\n"
            "【用户指令】\n"
            "1. /订阅动态 [uid] [过滤类型]\n"
            "   订阅指定 UP 主的动态。支持过滤类型：forward(转发), lottery(抽奖), video(视频), article(专栏), draw(图文)。\n"
            "   示例：/订阅动态 123456 video\n"
            "2. /订阅列表\n"
            "   查看当前会话的订阅列表。\n"
            "3. /订阅删除 [uid]\n"
            "   取消订阅指定 UP 主。\n"
            "4. /测试动态 [uid]\n"
            "   测试获取并发送指定 UP 主的最新动态（仅测试，不保存订阅）。\n"
            "\n"
            "【管理员指令】\n"
            "1. /bili_login\n"
            "   扫码登录 Bilibili。\n"
            "2. /bili_logout\n"
            "   退出登录。\n"
            "3. /全局订阅 [umo] [uid]\n"
            "   为指定会话添加订阅。\n"
            "4. /全局删除 [umo]\n"
            "   删除指定会话的所有订阅。\n"
            "5. /全局列表\n"
            "   查看所有会话的订阅情况。\n"
            "6. /推送测试 [uid]\n"
            "   测试直播推送状态。\n"
            "━━━━━━━━━━━━━━\n"
        )
        return MessageEventResult().message(help_text)

    @command("测试动态", alias={"动态测试"})
    async def sub_test(self, event: AstrMessageEvent, uid: str):
        """测试订阅功能。仅测试获取动态与渲染图片功能，不保存订阅信息。"""
        if not uid.isdigit():
            return MessageEventResult().message("UID 格式错误")

        sub_user = event.unified_msg_origin
        dyn = await self.bili_client.get_latest_dynamics(int(uid))
        if dyn:
            result_list = await self.dynamic_listener._parse_and_filter_dynamics(
                dyn,
                {
                    "uid": uid,
                    "filter_types": [],
                    "filter_regex": [],
                    "last": "",
                    "recent_ids": [],
                },
            )

            sent = 0
            has_sent = False
            for render_data, dyn_id in result_list:
                if render_data:
                    if sent < self.dynamic_listener.dynamic_limit:
                        await self.dynamic_listener._handle_new_dynamic(
                            sub_user, render_data, dyn_id
                        )
                        sent += 1
                        has_sent = True
                        await asyncio.sleep(10)
                    else:
                        break

            if not has_sent:
                return MessageEventResult().message(
                    "测试失败：最新动态无法解析或被过滤"
                )
        else:
            return MessageEventResult().message("测试失败：获取动态API返回空")

    @command("bili_push_live", alias={"推送直播"})
    @permission_type(PermissionType.ADMIN)
    async def push_live(self, event: AstrMessageEvent):
        """调试指令：立即检测并推送当前已订阅且正在直播的直播间信息。"""
        sub_user = event.unified_msg_origin
        await self.dynamic_listener.push_all_live_status(sub_user)

    @command("bili_push_test", alias={"推送测试"})
    @permission_type(PermissionType.ADMIN)
    async def push_test(self, event: AstrMessageEvent, uid: str):
        """测试指令：推送一个正在直播的主播，把开播 直播中 下播 三种状态都发送出来，如果未开播就设置一个单独的未开播状态。用法：/推送测试 [uid]"""
        if not uid.isdigit():
            return MessageEventResult().message("请输入正确的UID。")

        sub_user = event.unified_msg_origin
        await self.dynamic_listener.test_push(sub_user, int(uid))

    async def terminate(self):
        if (
            hasattr(self, "dynamic_listener_task")
            and self.dynamic_listener_task
            and not self.dynamic_listener_task.done()
        ):
            self.dynamic_listener_task.cancel()
            try:
                await self.dynamic_listener_task
            except asyncio.CancelledError:
                logger.info(
                    "astrbot_plugin_zybilibili 动态监听任务已在 terminate 时成功取消。"
                )
            except Exception as e:
                logger.error(f"等待 dynamic_listener_task 取消完成时发生错误: {e}")

        if (
            hasattr(self, "refresh_task")
            and self.refresh_task
            and not self.refresh_task.done()
        ):
            self.refresh_task.cancel()
            try:
                await self.refresh_task
            except asyncio.CancelledError:
                logger.info(
                    "astrbot_plugin_zybilibili 凭据刷新任务已在 terminate 时成功取消。"
                )
            except Exception as e:
                logger.error(f"等待 refresh_task 取消完成时发生错误: {e}")

        if self._restart_task and not self._restart_task.done():
            self._restart_task.cancel()
            try:
                await self._restart_task
            except asyncio.CancelledError:
                pass
