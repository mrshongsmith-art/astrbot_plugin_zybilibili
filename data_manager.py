import json
import os
from typing import Any

from astrbot.api import logger
from astrbot.api.star import StarTools

from .constant import DATA_PATH, DEFAULT_CFG, RECENT_DYNAMIC_CACHE


class DataManager:
    """
    负责管理插件的订阅数据，包括加载、保存和修改。
    """

    def __init__(self):
        new_plugin_name = "astrbot_plugin_zybilibili"

        new_data_dir = StarTools.get_data_dir(plugin_name=new_plugin_name)
        new_data_file = os.path.join(new_data_dir, f"{new_plugin_name}.json")

        # 兼容 v1 旧数据路径
        if os.path.exists(DATA_PATH) and not os.path.exists(new_data_file):
            # 复制旧数据文件到标准路径
            os.makedirs(os.path.dirname(new_data_file), exist_ok=True)
            with open(DATA_PATH, encoding="utf-8-sig") as src:
                with open(new_data_file, "w", encoding="utf-8") as dst:
                    dst.write(src.read())
            logger.info(f"已将旧数据文件迁移到标准路径: {new_data_file}")

        self.path = new_data_file
        self.data = self._load_data()

    def _load_data(self) -> dict[str, Any]:
        """
        从 JSON 文件加载数据。如果文件不存在，则创建并使用默认配置。
        """
        if not os.path.exists(self.path):
            logger.info(f"数据文件不存在，将创建于: {self.path}")
            # 确保目录存在
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8-sig") as f:
                json.dump(DEFAULT_CFG, f, ensure_ascii=False, indent=4)
            return DEFAULT_CFG

        with open(self.path, encoding="utf-8-sig") as f:
            return json.load(f)

    async def save(self):
        """Save subscription data to disk.

        Returns:
            None.
        """
        self.save_sync()

    def save_sync(self):
        """Save subscription data to disk synchronously.

        Returns:
            None.
        """
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)

    def get_all_subscriptions(self) -> dict[str, list[dict[str, Any]]]:
        """
        获取所有的订阅列表。
        """
        return self.data.get("bili_sub_list", {})

    def get_subscriptions_by_user(self, sub_user: str) -> list[dict[str, Any]] | None:
        """
        根据 sub_user 获取其订阅的UP主列表。
        sub_user: 订阅用户的唯一标识, 形如 "aipcqhttp:GroupMessage:123456"
        """
        return self.get_all_subscriptions().get(sub_user)

    def get_subscription(self, sub_user: str, uid: int) -> dict[str, Any] | None:
        """
        获取特定用户对特定UP主的订阅信息。
        """
        user_subs = self.get_subscriptions_by_user(sub_user)
        if user_subs:
            for sub in user_subs:
                if sub.get("uid") == str(uid) or sub.get("uid") == uid:
                    return sub
        return None

    async def add_subscription(self, sub_user: str, sub_data: dict[str, Any]):
        """
        为用户添加一条新的订阅。
        """
        all_subs = self.get_all_subscriptions()
        if sub_user not in all_subs:
            all_subs[sub_user] = []
        uid = sub_data.get("uid")
        existing = self.get_subscription(sub_user, uid) if uid is not None else None
        if existing:
            existing.update(sub_data)
        else:
            all_subs[sub_user].append(sub_data)
        await self.save()

    async def update_subscription(
        self, sub_user: str, uid: int, filter_types: list[str], filter_regex: list[str]
    ):
        """
        更新一个已存在的订阅的过滤条件。
        """
        sub = self.get_subscription(sub_user, uid)
        if sub:
            sub["filter_types"] = filter_types
            sub["filter_regex"] = filter_regex
            sub["enabled"] = True
            await self.save()
            return True
        return False

    def get_credential(self) -> dict[str, Any] | None:
        """
        获取保存的凭据。
        """
        return self.data.get("credential")

    async def set_credential(self, credential_data: dict[str, Any] | None):
        """
        保存凭据。
        """
        if credential_data is None:
            raise ValueError("credential_data 不能为空")
        self.data["credential"] = credential_data
        await self.save()

    async def clear_credential(self):
        """
        清除保存的凭据。
        """
        if "credential" in self.data:
            del self.data["credential"]
            await self.save()

    async def update_last_dynamic_id(self, sub_user: str, uid: int, dyn_id: str):
        """
        更新订阅的最新动态ID。
        """
        sub = self.get_subscription(sub_user, uid)
        if sub:
            sub["last"] = dyn_id
            history = sub.setdefault("recent_ids", [])
            if dyn_id:
                if dyn_id in history:
                    history.remove(dyn_id)
                history.insert(0, dyn_id)
                if len(history) > RECENT_DYNAMIC_CACHE:
                    del history[RECENT_DYNAMIC_CACHE:]
            await self.save()

    async def update_live_status(
        self, sub_user: str, uid: int, is_live: bool, **kwargs
    ):
        """
        更新特定订阅的直播状态。
        """
        sub = self.get_subscription(sub_user, uid)
        if sub:
            sub["is_live"] = is_live
            sub.update(kwargs)
            await self.save()

    async def remove_subscription(self, sub_user: str, uid: int) -> bool:
        """
        移除一条订阅。
        """
        user_subs = self.get_subscriptions_by_user(sub_user)
        if not user_subs:
            return False

        sub_to_remove = None
        for sub in user_subs:
            if sub.get("uid") == str(uid) or sub.get("uid") == uid:
                sub_to_remove = sub
                break

        if sub_to_remove:
            user_subs.remove(sub_to_remove)
            # 如果该用户已无任何订阅，可以选择移除该用户键
            if not user_subs:
                del self.data["bili_sub_list"][sub_user]
            await self.save()
            return True

        return False

    async def remove_all_for_user(self, sid: str):
        """
        移除一个用户的所有订阅（用于管理员指令）。
        """
        candidate = []
        for sub_user in self.get_all_subscriptions():
            third = sub_user.split(":")[2]
            if third == str(sid) or sid == sub_user:
                candidate.append(sub_user)

        if not candidate:
            msg = "未找到订阅"
            return msg

        if len(candidate) == 1:
            self.data["bili_sub_list"].pop(candidate[0])
            await self.save()
            msg = f"删除 {sid} 订阅成功"
            return msg

        msg = "找到多个订阅者: " + ", ".join(candidate)
        return msg
