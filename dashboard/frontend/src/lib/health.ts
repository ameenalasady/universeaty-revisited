import type {
  EmailHealth,
  Health,
  HealthLevel,
  SeatChecks,
  TextHealth,
  TextsNotSetUp,
} from "@/utils/api";
import { formatDateTime, formatShare, formatTime, plural } from "@/lib/format";

/** A word or two for the badge, and what to know if something is wrong */
export interface Verdict {
  level: HealthLevel;
  label: string;
  message: string | null;
}

/** "smtp.resend.com" is Resend, "email-smtp.us-east-1.amazonaws.com" is Amazon SES */
export function providerName(name: string | null): string {
  if (!name) return "Primary provider";
  const domain = name.split(".").at(-2) ?? name;
  if (domain === "amazonaws") return "Amazon SES";
  return domain[0].toUpperCase() + domain.slice(1);
}

export function judgeSeatChecks(checks: SeatChecks): Verdict {
  const missed = (hours: number) =>
    formatShare(checks.windows.find((w) => w.hours === hours)?.courses_missed_share);
  const { level } = checks;
  switch (checks.reason) {
    case "late":
      return {
        level,
        label: "Not running",
        message: checks.last
          ? `No check has finished since ${formatDateTime(checks.last.at)}. Nobody is alerted until checks run again.`
          : "The log has no finished check.",
      };
    case "many_missed":
      return {
        level,
        label: "Failing",
        message:
          "Most courses could not be checked in the last 30 minutes, so open seats are missed.",
      };
    case "some_missed":
      return {
        level,
        label: "Partly failing",
        message: `${missed(1)} of courses could not be checked in the last hour.`,
      };
    case "missed_earlier":
      return {
        level,
        label: "Working again",
        message: `Checks work now, but missed ${missed(24)} of courses in the last 24 hours.`,
      };
    default:
      return { level, label: "Working", message: null };
  }
}

export function judgeEmail(email: EmailHealth): Verdict {
  const { level, providers, backup, passed } = email;
  if (email.stopped) {
    return {
      level,
      label: "Stopped",
      message: "No provider takes emails right now. Alerts wait and are tried again.",
    };
  }
  if (passed > 0) {
    const reasons = providers.slice(0, passed).map((provider) => {
      const name = providerName(provider.name);
      switch (provider.skipped) {
        case "daily_share_used":
          return provider.alert_limit < provider.limit
            ? `${name} has only the emails left that are kept for access codes, until ${formatTime(provider.resets_at)}.`
            : `${name}'s daily limit is used up until ${formatTime(provider.resets_at)}.`;
        case "paused":
          return `${name} is paused until ${formatTime(provider.paused_until)} after failures or a limit.`;
        default:
          return `${name} did not take the last email.`;
      }
    });
    const next = passed < providers.length ? providerName(providers[passed].name) : backup.name;
    return {
      level,
      label: "Using the backup",
      message: `${reasons.join(" ")} Alerts go through ${next}.`,
    };
  }
  if (email.alerts_not_sent > 0) {
    return {
      level,
      label: "Some failed",
      message: `Sending an alert failed ${plural(email.alerts_not_sent, "time")} in the last 24 hours.`,
    };
  }
  return { level, label: "Working", message: null };
}

export function judgeTexts(texts: TextHealth | TextsNotSetUp): Verdict {
  const { level, off_reason } = texts;
  const settings = off_reason && `Off because of the settings: ${off_reason}`;
  if (texts.state === "not_set_up") return { level, label: "Not set up", message: settings };
  const waiting =
    texts.state !== "on" && texts.only_by_text > 0
      ? ` ${plural(texts.only_by_text, "watch has", "watches have")} only a phone number and can't be alerted now.`
      : "";
  switch (texts.state) {
    case "off":
      return {
        level,
        label: "Off",
        message: (settings || "Texts are turned off.") + waiting,
      };
    case "paused":
      return {
        level,
        label: "Paused",
        message:
          (texts.paused_until
            ? `Paused until ${formatTime(texts.paused_until)} after a failure.`
            : "Paused because the balance has not been read.") + waiting,
      };
    case "used_up":
      return {
        level,
        label: "Out of credit",
        message: `The credit or the budget is used up.${waiting}`,
      };
    case "daily_limit":
      return {
        level,
        label: "Daily limit reached",
        message: `All alerts for 24 hours are used up.${waiting}`,
      };
    default:
      return {
        level,
        label: texts.nearly_out ? "Nearly out of credit" : "On",
        message: null,
      };
  }
}

/** What the header says: the worst problem, and how many there are */
export function summarize(health: Health): { level: HealthLevel; text: string } {
  const problems = [
    { name: "Seat checks", ...judgeSeatChecks(health.seat_checks) },
    ...(health.email ? [{ name: "Email", ...judgeEmail(health.email) }] : []),
    ...(health.texts ? [{ name: "Texts", ...judgeTexts(health.texts) }] : []),
  ].filter((verdict) => verdict.level === "error" || verdict.level === "warning");
  const worst = problems.find((verdict) => verdict.level === "error") ?? problems[0];
  if (!worst && health.error) return { level: "error", text: "No database" };
  if (!worst) return { level: "ok", text: "All working" };
  const more = problems.length > 1 ? ` (+${problems.length - 1} more)` : "";
  return { level: worst.level, text: `${worst.name}: ${worst.label.toLowerCase()}${more}` };
}
