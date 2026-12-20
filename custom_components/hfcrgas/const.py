"""常量定义."""

DOMAIN = "hfcrgas"

# 每日轮询时间（可在集成选项中修改）
CONF_UPDATE_TIME = "update_time"
DEFAULT_UPDATE_TIME = "07:30"

# 燃气系统凌晨更新前一日数据，轮询时间不能早于实际更新时间
UPDATE_TIME_OPTIONS = ("03:30", "04:30", "05:30", "06:30", "07:30", "08:30")
