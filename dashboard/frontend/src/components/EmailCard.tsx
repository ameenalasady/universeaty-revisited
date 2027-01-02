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
  const limited = email?.providers.map((p) => ({ ...p, name: providerName(p.name) })) ?? [];
  const providers = email ? [...limited, email.backup] : [];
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
              limited.length > 0
                ? `Resets at ${formatTime(limited[0].resets_at)}, in ${formatDuration(limited[0].resets_at - Date.now() / 1000)}`
                : "Since midnight UTC"
            }
          />

          {limited.map((provider, i) => {
            const next = providers[i + 1].name;
            const reserve = provider.limit - provider.alert_limit;
            // Counted in the database, but not (or not yet) in the log as sent
            const other = Math.max(provider.used - provider.alerts - provider.codes, 0);
            return (
              <div key={provider.name} className="flex flex-col gap-2">
                <Row label={`${provider.name}'s daily limit`}>
                  {provider.used} of {provider.limit} used
                </Row>
                <Meter
                  label={`Emails used of ${provider.name}'s daily limit`}
                  limit={provider.limit}
                  mark={provider.alert_limit}
                  parts={[
                    { value: provider.alerts, color: ALERT_COLOR },
                    { value: provider.codes, color: CODE_COLOR },
                    { value: other, color: OTHER_COLOR },
                  ]}
                />
                <span className="text-[11px] text-muted-foreground">
                  {reserve > 0
                    ? `From the mark at ${provider.alert_limit}, alerts go through ${next}. The last ${reserve} are kept for access codes.`
                    : `When it is used up, emails go through ${next}.`}
                  {other > 0 && ` ${other} can't be told apart.`}
                </span>
              </div>
            );
          })}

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
