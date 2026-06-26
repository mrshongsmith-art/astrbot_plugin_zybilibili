LOGO_PATH = ""
BANNER_PATH = ""
VALID_FILTER_TYPES = {"forward", "lottery", "video", "article", "draw", "live"}
DATA_PATH = "data/bilibili.json"
DEFAULT_CFG = {
    "bili_sub_list": {},  # sub_user -> [{"uid": "uid", "last": "last_dynamic_id", ...}]
    "credential": None,
}

# 默认模板
DEFAULT_TEMPLATE = "default"

RECENT_DYNAMIC_CACHE = 4
