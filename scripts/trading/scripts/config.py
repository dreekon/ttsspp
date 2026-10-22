"""
集中配置管理模块。

从环境变量读取（可选），fallback 到从现有脚本提取的默认值。
"""

import os
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)


@dataclass
class Settings:
    # ─── 数据库 ───
    # 2026-10-22 修正：原默认 ~/projects/data/trading_data.db 早已不存在。
    # DB 已从本地 SQLite 迁到远程 StockDB(10.10.10.10:8000, DuckDB)，本地不留文件。
    # 该值现在只作为「本地回退路径」，仅在 REMOTE_DB=0 调试时才有意义；
    # 依赖它的检查须先看 is_remote_mode()。
    DB_PATH: str = field(default_factory=lambda: os.environ.get(
        "TRADING_DB_PATH",
        os.path.expanduser("~/projects/tsp/scripts/trading/data/trading_data.duckdb"),
    ))

    # ─── ETF 策略池（28只，M3动量轮动最终版） ───
    ETF_POOL: list[str] = field(default_factory=lambda: [
        # 宽基5
        "159338", "510500", "159845", "159915", "588000",
        # 消费3
        "159928", "512690", "159996",
        # 金融2
        "512800", "512070",
        # 医药3
        "159622", "512170", "513060",
        # 科技3
        "512480", "159732", "159819",
        # 新能源2
        "159611", "515030",
        # 周期3
        "512400", "515220", "518880",
        # 红利1
        "512890",
        # 传媒1
        "159869",
        # 家电1（已含在消费）
        # 军工1
        "159227",
        # 跨境4
        "513100", "513500", "513260", "159792",
    ])

    # ─── ETF 全量池（65只，来自 etf_track_nav.py） ───
    ETF_FULL_LIST: list[str] = field(default_factory=lambda: [
        "000300", "000905", "159107", "159217", "159530", "159611", "159622",
        "159647", "159688", "159732", "159745", "159766", "159780", "159781",
        "159782", "159790", "159792", "159825", "159841", "159845", "159865",
        "159869", "159892", "159915", "159928", "159941", "159985", "159992",
        "159995", "159996", "512010", "512480", "512580", "512660", "512670",
        "512800", "512880", "512980", "513060", "513090", "513100", "513300",
        "513820", "515220", "515230", "515790", "515880", "515980", "516120",
        "516150", "516160", "516670", "516910", "517090", "517260", "518880",
        "561190", "561800", "562880", "588000", "588050", "588080", "588400",
        "588810",
    ])

    # ─── ETF 名称映射 ───
    ETF_NAMES: dict[str, str] = field(default_factory=lambda: {
        "000300": "沪深300", "000905": "中证500", "159107": "商品", "159217": "交运",
        "159530": "创业板综", "159611": "电力", "159622": "创新药AH", "159647": "中药",
        "159688": "恒生互联网", "159732": "消费电子", "159745": "建材", "159766": "旅游",
        "159780": "碳中和", "159781": "科创", "159782": "双创", "159790": "新能源",
        "159792": "港股通", "159825": "农业", "159841": "证券", "159845": "中证1000",
        "159865": "养殖", "159869": "游戏", "159892": "恒生生物", "159915": "创业板",
        "159928": "消费", "159941": "纳指", "159985": "豆粕", "159992": "创新药",
        "159995": "芯片", "159996": "家电", "512010": "医药", "512480": "半导体",
        "512580": "新能源车", "512660": "军工", "512670": "国防", "512800": "银行",
        "512880": "证券", "512980": "传媒", "513060": "恒生医疗", "513090": "港股通",
        "513100": "纳指", "513300": "标普", "513820": "高股息", "515220": "煤炭",
        "515230": "软件", "515790": "光伏", "515880": "通信", "515980": "人工智能",
        "516120": "化工", "516150": "稀土", "516160": "新能源", "516670": "新能源",
        "516910": "计算机", "517090": "央企", "517260": "碳中和", "518880": "黄金",
        "561190": "双碳", "561800": "碳中和", "562880": "新能源", "588000": "科创50",
        "588050": "科创", "588080": "科创板", "588400": "科创", "588810": "科创",
    })

    # ─── 已知名称 fallback（来自 preclose_decision.py _KNOWN_NAMES） ───
    KNOWN_NAMES: dict[str, str] = field(default_factory=lambda: {
        "000300": "沪深300", "000905": "中证500", "000852": "中证1000",
        "000688": "科创50", "000932": "中证消费", "000933": "中证医药",
        "000989": "中证家电", "000993": "中证半导体", "000935": "中证人工智能",
        "000987": "中证材料", "000015": "红利指数", "000068": "中证稀土",
        "000985": "中证央企", "000066": "中证软件",
        "399006": "创业板指", "399102": "创业板综", "399389": "通信设备",
        "399412": "国证新能源", "399433": "中证农业", "399435": "中证畜牧",
        "399438": "中证电力", "399808": "中证新能源", "399967": "中证军工",
        "399971": "中证传媒", "399973": "中证国防", "399975": "中证证券",
        "399976": "中证环保", "399986": "中证银行", "399998": "中证煤炭",
        "931494": "消费电子", "931152": "创新药", "930641": "中药",
        "159845": "中证1000ETF", "159915": "创业板ETF", "159338": "国有大盘ETF",
        "159530": "机器人ETF", "588000": "科创50ETF", "159782": "双创50ETF",
        "510300": "沪深300ETF", "510500": "中证500ETF",
        "159928": "消费ETF", "159996": "家电ETF",
        "512800": "银行ETF", "512070": "保险ETF",
        "512480": "半导体ETF", "159732": "消费电子ETF", "515880": "通信ETF", "159819": "人工智能ETF",
        "159611": "电力ETF", "515030": "新能源车ETF",
        "512170": "医疗ETF", "159622": "创新药ETF",
        "515220": "煤炭ETF", "518880": "黄金ETF",
        "512890": "红利低波ETF",
        "159227": "航空航天ETF",
        "159869": "游戏ETF",
        "513090": "香港证券ETF", "513260": "恒生互联网ETF", "513100": "纳指ETF", "513500": "标普500ETF",
    })

    # ─── SOCKS5 代理地址（来自 proxy_utils.py） ───
    SOCKS5_HOST: str = field(default_factory=lambda: os.environ.get(
        "SOCKS5_HOST", "10.10.10.253",
    ))
    SOCKS5_PORT: int = field(default_factory=lambda: int(os.environ.get(
        "SOCKS5_PORT", "1080",
    )))

    @property
    def SOCKS5_PROXY(self) -> dict[str, str]:
        """返回 SOCKS5 代理字典（requests 格式）"""
        return {
            "http": f"socks5h://{self.SOCKS5_HOST}:{self.SOCKS5_PORT}",
            "https": f"socks5h://{self.SOCKS5_HOST}:{self.SOCKS5_PORT}",
        }

    # ─── 动量窗口（来自 trading_common.py） ───
    MOMENTUM_WINDOWS: dict[str, int] = field(default_factory=lambda: {
        "default": 20,
        "short": 3,
        "medium": 5,
        "long": 10,
        "extra_long": 60,
    })

    # ─── 风控参数（来自 preclose_decision.py） ───
    RISK_PARAMS: dict[str, Any] = field(default_factory=lambda: {
        "fixed_stop": -0.08,  # 固定止损 -8%
        "dd_trim": (0.08, 0.12, 0.18),  # 回撤止盈阈值
        "verify_days": 3,  # 加仓验证天数
        "mobile_stop_rules": [  # (盈利阈值, 止损价计算函数描述)
            {"profit_threshold": 0.10, "description": "成本价 * 0.92"},
            {"profit_threshold": 0.20, "description": "成本价"},
            {"profit_threshold": 0.30, "description": "最高价 * 0.90"},
            {"profit_threshold": float("inf"), "description": "最高价 * 0.85"},
        ],
    })


def setup_logging(
    level: int = logging.INFO,
    log_dir: Optional[str] = None,
    log_name: str = "trading.log",
) -> None:
    """统一日志配置。所有脚本统一调用此函数，不自行 basicConfig。

    格式: %(asctime)s | %(levelname)s | %(name)s | %(message)s
    输出: stdout + 文件（如果指定 log_dir）

    用法:
        from config import setup_logging
        setup_logging()
    """
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        handlers.append(logging.FileHandler(os.path.join(log_dir, log_name)))

    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )


settings = Settings()
