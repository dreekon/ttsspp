#!/bin/bash
# launchd 每天调一次（工作日 15:20 + 周六 10:00）：
#   - 周六 → yearly 模式（深交所全年，含未来日期）
#   - 其余 → daily 模式（AxData trade_cal 全量，幂等）
# 用星期几分派而不是两个 job: 同一个 plist 的 StartCalendarInterval 只能绑一组
# 固定的 ProgramArguments, 加一个 job 就要复制整份配置, 容易不一致。
case "$(date +%u)" in
  6) exec /bin/bash "$(dirname "$0")/trading_calendar_daily.sh" year ;;
  *) exec /bin/bash "$(dirname "$0")/trading_calendar_daily.sh" daily ;;
esac
