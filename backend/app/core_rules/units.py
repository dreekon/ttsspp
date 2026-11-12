"""单位换算的唯一落点：成交量（手）、成交额（元）、比例（小数制）。

「唯一」不是洁癖
================
单位错位是**静默**故障：100 倍误差不会抛异常、不会触发告警，表格照样渲染得
漂漂亮亮，只有人肉对比才发现。所以这里的原则是「能拒绝就拒绝，不能拒绝才换算」：

* `vol_unit` 只放行 `"lot"`（手）。全库实测 100% 是 `lot`，所以 `share` 分支
  在真实数据上**永不触发** —— 一旦触发只能是上游口径变了，必须显式失败。
* `amount` 恒为元。源端文档写 "thousand CNY" 是错的元数据（实测三只样本
  `vol × 100 × price` 与 `amount` 量级吻合），**绝不 ×1000**。
* 比例统一小数制（0.0146 = 1.46%），百分制入口必须显式声明。

不做大小写/空白宽容：`"LOT "` 与 `"lot"` 视为不同单位。上游连写法都变了，
本身就是需要人看一眼的信号；宽容地猜过去等于把信号抹掉。
"""

from __future__ import annotations

from typing import Any


class UnitError(ValueError):
    """单位契约被打破（源端声明的单位不在白名单内）。

    继承 `ValueError` 而不是自定义基类，是为了让既有 `except ValueError`
    的调用点也能接住；同时它是一个**独立可捕获**的类型，上层可以据此把
    任务标成 `failed` 而不是「成功的空表」。
    """


def to_float(value: Any) -> float | None:
    """宽容转 float：`None` / 不可解析 → `None`（不抛、不猜 0）。"""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def check_vol_unit(
    vol_unit: Any,
    *,
    symbol: str | None = None,
    detail: str = "",
    unit_error: type[Exception] = UnitError,
) -> bool:
    """校验一个 `vol_unit` 声明。返回「是否声明了单位」。

    这是 `norm_vol` 与批量路径**共用的唯一判定**：批量路径（例如分钟行向量化
    转换）先对 `vol_unit` 的去重值逐个调本函数，再整列取值 —— 两处口径若各写
    一份，向量化版本就会悄悄放宽标量版本。

    `detail` 用于批量路径补充上下文（例如样本代码），不影响判定。
    """
    if vol_unit is None:
        return False
    unit = str(vol_unit)
    if not unit.strip():
        return False
    if unit != "lot":
        raise unit_error(
            f"成交量单位不是 lot (实际={vol_unit!r}, symbol={symbol or '未知'}"
            f"{', ' + detail if detail else ''}), "
            "源端口径可能已变更, 需人工确认后再放行; "
            "不要假设 share 就 ÷100 —— 猜错是 100 倍误差且不会报错"
        )
    return True


def norm_vol(
    vol: Any,
    vol_unit: str | None,
    *,
    symbol: str | None = None,
    unit_error: type[Exception] = UnitError,
) -> float | None:
    """成交量 → **手**。只接受 `lot`；其它任何单位声明一律抛 `unit_error`。

    参数
    ----
    unit_error:
        抛出的异常类型。插件可以传自己的子类（例如 axdata 的
        `AxDataUnitError(ProviderRequestError)`），从而让上层既有的
        「明确失败必须抛」通路原样接管，而判定逻辑仍然只有这一份。

    行为表
    ------
    | `vol_unit` | 行为 |
    | --- | --- |
    | `"lot"`（严格相等） | 原值 → float |
    | `None` / 空白 | 返回 `None`（未声明单位，不猜） |
    | `"share"` | 抛错 |
    | 任何其它值（含 `"LOT"` / `"LOT "` / `"手"`） | 抛错 |

    单位校验**先于**取值：即使该行 `vol` 为 `None`，只要单位声明非法就抛错 ——
    口径是 schema 级契约，与某一行有没有值无关。
    """
    if not check_vol_unit(vol_unit, symbol=symbol, unit_error=unit_error):
        return None
    return to_float(vol)


def norm_amount(amount: Any) -> float | None:
    """成交额 → **元**。恒等映射，存在只为「有唯一可测/可断点的换算点」。

    源端文档里的 "thousand CNY" 是错的元数据；实测 AxData `amount` 就是元
    （510050.SH 20261106：6,231,907 手 × 100 × 2.902 ≈ 18.05 亿）。**绝不 ×1000。**
    """
    return to_float(amount)


def norm_pct(pct: Any, *, source_unit: str = "percent") -> float | None:
    """比例值 → **小数制**（0.0146 = 1.46%）。`percent` 除以 100，`decimal` 原样。"""
    value = to_float(pct)
    if value is None:
        return None
    if source_unit == "percent":
        return value / 100.0
    if source_unit == "decimal":
        return value
    raise UnitError(
        f"未知的 source_unit: {source_unit!r} (只接受 percent / decimal)"
    )


def shares_to_lots(shares: Any) -> float | None:
    """股 → 手（÷100，向下取整）。只用于**源端明确给股**的场合。

    与 `norm_vol` 的区别：`norm_vol` 处理「源端自己声明单位」的行（拒绝换算），
    本函数处理「源端口径已确认是股」的接口（例如扶摇 `historical/dump`）。
    """
    value = to_float(shares)
    if value is None:
        return None
    return float(int(value / 100.0))


__all__ = [
    "UnitError",
    "check_vol_unit",
    "norm_amount",
    "norm_pct",
    "norm_vol",
    "shares_to_lots",
    "to_float",
]
