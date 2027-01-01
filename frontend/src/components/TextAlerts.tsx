import React, { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, MessageSquareText } from "lucide-react";
import { toast } from "sonner";
import {
  confirmSmsCode,
  getSmsStatus,
  removeSmsNumber,
  requestSmsCode,
  setSmsEnabled,
  SmsStatus,
} from "../services/api";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

const buttonClass = "h-11 rounded-lg sm:h-9";

/** One sentence about where things stand, for someone with or without a number. */
function describe({ status, phone, code_sent_to, texts_left, total_limit }: SmsStatus): string {
  if (status === "used_up") {
    return "Text alerts have run out. You'll still get every alert by email.";
  }
  if (texts_left === 0) {
    return `You've had all ${total_limit} of your texts. You'll still get every alert by email.`;
  }
  if (status === "paused") {
    return "Text alerts are paused right now. You'll still get every alert by email.";
  }
  if (!phone) {
    return code_sent_to
      ? `Enter the code we sent to the number ending in ${code_sent_to}.`
      : "Get a text as well as the email when a seat opens.";
  }
  if (phone.enabled) {
    return `On for the number ending in ${phone.last_digits}. You have ${texts_left} of ${total_limit} texts left.`;
  }
  switch (phone.off_reason) {
    case "stopped":
      return `Off because the number ending in ${phone.last_digits} replied STOP. To get texts again, reply START to our last text, then turn them on here.`;
    case "undeliverable":
      return `Off because our texts to the number ending in ${phone.last_digits} didn't arrive. Check that it can get texts before you turn them on again.`;
    default:
      return `Off for the number ending in ${phone.last_digits}.`;
  }
}

/**
 * Text message settings on the Manage page. Shows nothing if the server doesn't send texts.
 */
export const TextAlerts: React.FC = () => {
  const queryClient = useQueryClient();
  const [isEnteringNumber, setIsEnteringNumber] = useState(false);
  const [number, setNumber] = useState("");
  const [code, setCode] = useState("");

  const { data: sms } = useQuery({
    queryKey: ["smsStatus"],
    queryFn: getSmsStatus,
    retry: false,
  });

  // Every change returns the new status
  const mutation = useMutation({
    mutationFn: (change: () => Promise<SmsStatus>) => change(),
    onSuccess: (data) => queryClient.setQueryData(["smsStatus"], data),
    onError: (error: Error) => {
      toast.error(error.message);
      queryClient.invalidateQueries({ queryKey: ["smsStatus"] });
    },
  });

  if (!sms || sms.status === "off") return null;

  const { phone } = sms;
  const canText = sms.status === "available" && sms.texts_left !== 0;
  const showNumberForm = canText && !phone && isEnteringNumber;
  const showCodeForm = canText && !phone && !isEnteringNumber && !!sms.code_sent_to;
  const isOff = canText && !!phone && !phone.enabled;

  const handleRequestCode = (e: React.FormEvent) => {
    e.preventDefault();
    mutation.mutate(() => requestSmsCode(number), {
      onSuccess: () => {
        setCode("");
        setIsEnteringNumber(false);
      },
    });
  };

  const handleConfirm = (e: React.FormEvent) => {
    e.preventDefault();
    mutation.mutate(() => confirmSmsCode(code), {
      onSuccess: () => {
        toast.success("Text alerts are on");
        setNumber("");
      },
    });
  };

  const handleRemove = () =>
    mutation.mutate(removeSmsNumber, { onSuccess: () => toast.success("Phone number removed") });

  const terms = (
    <p className="text-xs leading-relaxed text-pretty text-muted-foreground">
      By {phone ? "turning texts on" : "asking for a code"}, you agree to get texts from Universeaty
      about seats you watch, at any time of day, up to {sms.daily_limit} a day and {sms.total_limit}{" "}
      in total. Message and data rates may apply. Reply STOP to end.
    </p>
  );

  return (
    <section
      aria-labelledby="text-alerts-title"
      className="space-y-4 rounded-xl border border-border/50 bg-muted/10 p-4 sm:p-5"
    >
      <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between sm:gap-6">
        <div className="flex items-start gap-3 sm:gap-4">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary sm:size-11">
            <MessageSquareText className="size-5" />
          </div>
          <div className="min-w-0 space-y-1">
            <h3
              id="text-alerts-title"
              className="text-base leading-tight font-semibold tracking-tight"
            >
              Text Alerts
            </h3>
            <p
              aria-live="polite"
              className="text-sm leading-relaxed text-pretty text-muted-foreground"
            >
              {showNumberForm ? "We'll text you a code to confirm your number." : describe(sms)}
            </p>
          </div>
        </div>

        {canText && !phone && !showNumberForm && !showCodeForm && (
          <Button
            variant="outline"
            className={`${buttonClass} w-full sm:w-auto`}
            onClick={() => setIsEnteringNumber(true)}
          >
            Add Phone Number
          </Button>
        )}
        {phone && (
          <div className="flex gap-2 sm:shrink-0">
            {canText && (
              <Button
                variant={phone.enabled ? "outline" : "default"}
                className={`${buttonClass} flex-1`}
                disabled={mutation.isPending}
                onClick={() => mutation.mutate(() => setSmsEnabled(!phone.enabled))}
              >
                {phone.enabled ? "Turn Off" : "Turn On"}
              </Button>
            )}
            <Button
              variant="outline"
              className={`${buttonClass} flex-1 hover:border-destructive/30 hover:bg-destructive/5 hover:text-destructive`}
              disabled={mutation.isPending}
              onClick={handleRemove}
            >
              Remove Number
            </Button>
          </div>
        )}
      </div>

      {isOff && terms}

      {showNumberForm && (
        <form onSubmit={handleRequestCode} className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor="sms-number">Canadian Mobile Number</Label>
            <div className="flex flex-col gap-3 sm:flex-row">
              <Input
                id="sms-number"
                type="tel"
                autoComplete="tel"
                placeholder="905 555 0123"
                value={number}
                onChange={(e) => setNumber(e.target.value)}
                required
                autoFocus
                className="h-11 rounded-lg sm:h-9 sm:max-w-60"
              />
              <Button type="submit" className={buttonClass} disabled={mutation.isPending}>
                {mutation.isPending && <Loader2 className="animate-spin" />}
                Text Me a Code
              </Button>
              <Button
                type="button"
                variant="ghost"
                className={`${buttonClass} text-muted-foreground`}
                onClick={() => setIsEnteringNumber(false)}
              >
                Cancel
              </Button>
            </div>
          </div>
          {terms}
        </form>
      )}

      {showCodeForm && (
        <form onSubmit={handleConfirm} className="space-y-2">
          <Label htmlFor="sms-code">Code</Label>
          <div className="flex flex-col gap-3 sm:flex-row">
            <Input
              id="sms-code"
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              placeholder="123456"
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, "").slice(0, 6))}
              required
              className="h-11 rounded-lg font-mono tracking-[0.2em] sm:h-9 sm:max-w-60"
            />
            <Button type="submit" className={buttonClass} disabled={mutation.isPending}>
              {mutation.isPending && <Loader2 className="animate-spin" />}
              Confirm
            </Button>
            <Button
              type="button"
              variant="ghost"
              className={`${buttonClass} text-muted-foreground`}
              onClick={() => setIsEnteringNumber(true)}
            >
              Change or Resend
            </Button>
          </div>
        </form>
      )}
    </section>
  );
};

export default TextAlerts;
