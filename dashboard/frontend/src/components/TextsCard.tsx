import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { MessageSquareText } from "lucide-react";

import { ChartTooltip } from "@/components/ChartTooltip";
import {
  HealthCard,
  Headline,
  Meter,
  Problems,
  Row,
  SeriesKey,
  SmallLabel,
} from "@/components/HealthCard";
import type { Health, TextHealth } from "@/utils/api";
import { formatDollars, plural, timeAgo } from "@/lib/format";
import { judgeTexts } from "@/lib/health";
import { ALERT_COLOR, CODE_COLOR } from "@/lib/colors";

/** The names that the backend logs, in words */
const REASONS: Record<string, string> = {
  UNSUBSCRIBED: "replied STOP",
  BAD_NUMBER: "the number can't get texts",
  REJECTED: "refused by Twilio",
  ACCOUNT_PROBLEM: "problem with the Twilio account",
  UNKNOWN: "no answer, so it may have arrived",
  DAILY_LIMIT: "the number had its texts for the day",
  DAILY_LIMIT_ALL: "daily limit for everyone",
  TOTAL_LIMIT: "the number had all its texts",
  USED_UP: "out of credit",
  PAUSED: "texts were paused",
  OFF: "texts were off",
};

function describeProblem({ kind, to, reason }: TextHealth["problems"][number]): string {
  const why = REASONS[reason] ?? reason;
  if (kind === "removed") return `${to} was removed from its watches: ${why}`;
  return `Alert${to ? ` to ${to}` : ""}: ${why}`;
}

function daysLeft(days: number | null): string {
  if (days === null) return "None sent in the last 7 days";
  if (days < 1) return "Less than a day at the pace of the last 7 days";
  if (days > 365) return "More than a year at the pace of the last 7 days";
  return `About ${plural(Math.round(days), "day")} at the pace of the last 7 days`;
}

function Details({ texts }: { texts: TextHealth }) {
  const day = texts.last_24h;
  const hadCodes = texts.per_day.some((d) => d.codes > 0);
  return (
    <>
      <Headline
        value={
          texts.texts_left > 0 ? `About ${plural(texts.texts_left, "text")} left` : "No texts left"
        }
        note={texts.texts_left > 0 && daysLeft(texts.days_left)}
      />

      <div className="flex flex-col gap-2">
        <Row label="Twilio balance">
          {texts.balance ? (
            <>
              {formatDollars(texts.balance.dollars)}{" "}
              <span className="font-normal text-muted-foreground">
                read {timeAgo(texts.balance.at)}
              </span>
            </>
          ) : (
            "Not in the log"
          )}
        </Row>
        <Row label="Spent of the budget">
          {formatDollars(texts.spent)} of {formatDollars(texts.budget)}
        </Row>
        <Meter
          label="Spent of the budget"
          limit={texts.budget}
          parts={[{ value: texts.spent, color: "var(--foreground)" }]}
        />
        <span className="text-[11px] text-muted-foreground">
          Texts also stop when the balance is down to {formatDollars(texts.min_balance)}.
        </span>
      </div>

      <div className="flex flex-col gap-2">
        <SmallLabel>Last 24 hours</SmallLabel>
        <Row label={<SeriesKey color={ALERT_COLOR}>Alerts</SeriesKey>}>
          {day.alerts} of {day.alert_limit}
        </Row>
      </div>

      <div className="flex flex-col gap-1">
        <SmallLabel>Texts per day, last 14 days</SmallLabel>
        <div className="h-20 w-full">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={texts.per_day} margin={{ top: 4, right: 0, bottom: 0, left: 0 }}>
              <XAxis
                dataKey="date"
                tick={{ fill: "hsl(0, 0%, 60%)", fontSize: 10 }}
                tickLine={false}
                axisLine={false}
                tickFormatter={(value: string) => value.slice(5)}
                interval="preserveStartEnd"
                minTickGap={40}
                height={16}
              />
              <YAxis
                width={24}
                tick={{ fill: "hsl(0, 0%, 60%)", fontSize: 10 }}
                tickLine={false}
                axisLine={false}
                allowDecimals={false}
                tickCount={3}
              />
              <Tooltip content={<ChartTooltip />} cursor={{ fill: "rgba(255,255,255,0.04)" }} />
              <Bar dataKey="alerts" name="Alerts" stackId="texts" fill={ALERT_COLOR} />
              {hadCodes && (
                <Bar dataKey="codes" name="Sign-in codes" stackId="texts" fill={CODE_COLOR} />
              )}
            </BarChart>
          </ResponsiveContainer>
        </div>
        {hadCodes && (
          <div className="flex gap-4 text-xs text-muted-foreground">
            <SeriesKey color={ALERT_COLOR}>Alerts</SeriesKey>
            <SeriesKey color={CODE_COLOR}>Sign-in codes</SeriesKey>
          </div>
        )}
      </div>

      <Problems
        title="Not accepted in 24 hours"
        count={texts.problem_count}
        problems={texts.problems.map((p) => ({ at: p.at, text: describeProblem(p) }))}
      />
    </>
  );
}

export function TextsCard({ texts }: { texts: Health["texts"] | undefined }) {
  return (
    <HealthCard
      title="Texts"
      icon={<MessageSquareText className="h-4 w-4" />}
      verdict={texts ? judgeTexts(texts) : null}
    >
      {texts?.state === "not_set_up" && (
        <p className="text-xs text-muted-foreground">
          Alerts go out by email only. To add texts, see backend/SMS_SETUP.md.
        </p>
      )}
      {texts && texts.state !== "not_set_up" && <Details texts={texts} />}
    </HealthCard>
  );
}

export default TextsCard;
