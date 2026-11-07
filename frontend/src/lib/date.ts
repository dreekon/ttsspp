/** 北京时间日期工具 — 所有 YYYY-MM-DD 默认值的唯一来源。 */
export function cnDate(value: Date): string {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(value)
}

export function cnToday(now = new Date()): string {
  return cnDate(now)
}

/** 北京时间此刻 'HH:MM' (24 小时制)。 */
export function cnNowHHMM(): string {
  return new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Shanghai',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(new Date())
}
