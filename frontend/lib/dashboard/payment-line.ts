// Compare ISO calendar dates against the forecast start, independent of the browser clock.
export function paymentLine(label: string, money: string, date: string, seriesStart?: string): string {
  return seriesStart && date < seriesStart
    ? `Payment ${money} was due ${date}`
    : `${label} ${money} on ${date}`;
}
