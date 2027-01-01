import { Mail } from "lucide-react";

import {
  HealthCard,
  Headline,
  Meter,
  Problems,
  Row,
  SeriesKey,
  SmallLabel,
} from "@/components/HealthCard";
import type { EmailHealth } from "@/utils/api";
import { formatDuration, formatTime, plural } from "@/lib/format";
import { judgeEmail, providerName } from "@/lib/health";
import { ALERT_COLOR, CODE_COLOR, OTHER_COLOR } from "@/lib/colors";

export function EmailCard({ email }: { email: EmailHealth | null | undefined }) {
  const primary = email?.primary;
  // Counted in the database, but not (or not yet) in the log as sent
  const other = primary ? Math.max(primary.used - primary.alerts - primary.codes, 0) : 0;
  const providers = email
    ? [...(primary ? [{ ...primary, name: providerName(primary.name) }] : []), email.backup]
    : [];
  const sent = providers.reduce((sum, p) => sum + p.alerts + p.codes, 0);

  return (
    <HealthCard
      title="Email"
      icon={<Mail className="h-4 w-4" />}
      verdict={email ? judgeEmail(email) : null}
    >
      {email && (
        <>
          <Headline
            value={`${plural(sent, "email")} today`}
            note={
              primary
                ? `Resets at ${formatTime(primary.resets_at)}, in ${formatDuration(primary.resets_at - Date.now() / 1000)}`
                : "Since midnight UTC"
            }
          />

          {primary && (
            <div className="flex flex-col gap-2">
              <Row label={`${providerName(primary.name)}'s daily limit`}>
                {primary.used} of {primary.limit} used
              </Row>
              <Meter
                label="Emails used of the daily limit"
                limit={primary.limit}
                mark={primary.alert_limit}
                parts={[
                  { value: primary.alerts, color: ALERT_COLOR },
                  { value: primary.codes, color: CODE_COLOR },
                  { value: other, color: OTHER_COLOR },
                ]}
              />
              <span className="text-[11px] text-muted-foreground">
                From the mark at {primary.alert_limit}, alerts go through {email.backup.name}. The
                last {primary.limit - primary.alert_limit} are kept for access codes.
                {other > 0 && ` ${other} can't be told apart.`}
              </span>
            </div>
          )}

          <table className="w-full text-xs tabular-nums">
            <thead>
              <tr>
                <th className="pb-1.5 text-left">
                  <SmallLabel>Sent today</SmallLabel>
                </th>
                <th className="pb-1.5 text-right font-normal">
                  <SeriesKey color={ALERT_COLOR}>Alerts</SeriesKey>
                </th>
                <th className="pb-1.5 text-right font-normal">
                  <SeriesKey color={CODE_COLOR}>Codes</SeriesKey>
                </th>
              </tr>
            </thead>
            <tbody>
              {providers.map((provider, i) => (
                <tr key={provider.name}>
                  <td className="pt-1 text-muted-foreground">
                    {provider.name}
                    {i > 0 && " (backup)"}
                  </td>
                  <td className="pt-1 text-right font-semibold">{provider.alerts}</td>
                  <td className="pt-1 text-right font-semibold">{provider.codes}</td>
                </tr>
              ))}
            </tbody>
          </table>

          <Problems
            title="Problems in 24 hours"
            count={email.problem_count}
            problems={email.problems}
          />
        </>
      )}
    </HealthCard>
  );
}

export default EmailCard;
